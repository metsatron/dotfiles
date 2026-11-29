/**
 * helmcortex-skills-index - the seat-side reader for compile's per-(scope, substrate) index.
 *
 * It reads ONE index file (`<workspace>/<substrate-dir>/skills.index.v1.json`), offers its entries,
 * and never parses SKILLS.md. Freshness is checked by hashing the source file - read to hash, not to
 * parse - and an unverifiable source is a log line, not an outage.
 *
 * Contract: ctx.get("skills").list(options?) -> summaries with name, description, whenToUse?,
 * source, provider, invocation {model,user}. Body text is never returned; the harness loads it from
 * body_path when a skill is invoked.
 *
 * Behaviour, exhaustively (rev 5 §Provider behaviour):
 *   1. missing or malformed index -> empty catalogue + one log line, never throw;
 *   2. floor entries are always offered, whatever `only:` says; naming one in `only:` warns;
 *   3. `only:` names the index does not hold are dropped and logged;
 *   4. source unreadable -> "source unverifiable", serve the index;
 *   5. never writes, never parses SKILLS.md.
 */

import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';

export const name = 'helmcortex-skills-index';
export const SCHEMA = 'helmcortex.skills-index.v1';

export function parseIndex(text) {
  let data;
  try {
    data = JSON.parse(text);
  } catch (error) {
    return { ok: false, reason: 'invalid JSON: ' + (error instanceof Error ? error.message : String(error)) };
  }
  if (data === null || typeof data !== 'object' || Array.isArray(data)) return { ok: false, reason: 'not an object' };
  if (data.schema !== SCHEMA) return { ok: false, reason: 'schema mismatch: ' + String(data.schema) };
  if (!Array.isArray(data.entries)) return { ok: false, reason: 'entries is not an array' };
  const entries = [];
  for (const entry of data.entries) {
    if (entry === null || typeof entry !== 'object') continue;
    if (typeof entry.name !== 'string' || entry.name.trim() === '') continue;
    if (typeof entry.body_path !== 'string' || entry.body_path.trim() === '') continue;
    entries.push(entry);
  }
  return { ok: true, index: { ...data, entries } };
}

/** Floor first? No: catalogue order is file order, so two loads are byte-identical and diffable. */
export function select(index, only) {
  const floor = index.entries.filter((entry) => entry.floor === true);
  const floorNames = new Set(floor.map((entry) => entry.name));
  const warnings = [];
  let offered = index.entries;
  if (Array.isArray(only) && only.length > 0) {
    const wanted = new Set(only);
    for (const wantedName of wanted) {
      if (floorNames.has(wantedName)) warnings.push(`"${wantedName}" is a floor entry and is offered regardless of only:`);
    }
    const present = new Set(index.entries.map((entry) => entry.name));
    for (const wantedName of wanted) {
      if (!present.has(wantedName)) warnings.push(`"${wantedName}" named in only: is not in the index`);
    }
    offered = index.entries.filter((entry) => wanted.has(entry.name) || entry.floor === true);
  }
  return { entries: offered, warnings };
}

function sha256(text) {
  return createHash('sha256').update(text, 'utf8').digest('hex');
}

export function createRegistry({ indexPath, sourcePath, source, only, provider = 'helmcortex', log = () => console.warn } = {}) {
  // `source` is the config name and `sourcePath` the internal one; accept either so a caller that
  // mirrors apply()'s config keys gets the same behaviour as the deployed plugin.
  sourcePath = sourcePath ?? source;
  let loaded = null;
  let logged = new Set();

  function once(key, message) {
    if (logged.has(key)) return;
    logged.add(key);
    log(message);
  }

  function loadIndex() {
    if (loaded !== null) return loaded;
    if (typeof indexPath !== 'string' || indexPath === '') {
      once('no-index', 'skills-index: no index path configured; catalogue is empty');
      loaded = { entries: [] };
      return loaded;
    }
    let text;
    try {
      text = readFileSync(indexPath, 'utf8');
    } catch (error) {
      once('index-missing', `skills-index: cannot read ${indexPath}; catalogue is empty`);
      loaded = { entries: [] };
      return loaded;
    }
    const parsed = parseIndex(text);
    if (!parsed.ok) {
      once('index-bad', `skills-index: ${indexPath} is not usable (${parsed.reason}); catalogue is empty`);
      loaded = { entries: [] };
      return loaded;
    }
    const { entries, warnings } = select(parsed.index, only);
    for (const warning of warnings) once('warn:' + warning, 'skills-index: ' + warning);
    loaded = { entries, index: parsed.index, warnings };
    return loaded;
  }

  function checkFreshness(index) {
    const recorded = index?.source?.sha256;
    if (typeof recorded !== 'string' || recorded === '') return;
    let live;
    try {
      live = sha256(readFileSync(sourcePath ?? index?.source?.path ?? '', 'utf8'));
    } catch {
      once('unverifiable', 'skills-index: source unverifiable' + (sourcePath ? ` (${sourcePath})` : ''));
      return;
    }
    if (live !== recorded) {
      once('stale:' + live, `skills-index: stale index - source ${sourcePath ?? index?.source?.path} no longer matches the recorded sha256; serving the index anyway`);
    }
  }

  return {
    async list() {
      try {
        const { entries, index } = loadIndex();
        if (index) checkFreshness(index);
        return entries.map((entry) => ({
          name: entry.name,
          description: typeof entry.description === 'string' ? entry.description : '',
          ...(typeof entry.when_to_use === 'string' && entry.when_to_use ? { whenToUse: entry.when_to_use } : {}),
          source: typeof entry.body_path === 'string' ? entry.body_path : '',
          provider,
          invocation: {
            model: entry.model_invocable !== false,
            user: entry.user_invocable !== false,
          },
        }));
      } catch (error) {
        once('list-failed', 'skills-index: list failed: ' + (error instanceof Error ? error.message : String(error)));
        return [];
      }
    },
  };
}

export function apply(ctx, config = {}) {
  const registry = createRegistry({
    indexPath: config.index,
    sourcePath: config.source,
    only: config.only,
    provider: config.provider ?? 'helmcortex',
  });
  ctx.provide('skills', registry);
  return registry;
}
