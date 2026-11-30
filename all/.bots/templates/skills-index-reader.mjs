/**
 * helmcortex-skills-index - a skill PROVIDER over compile's per-(scope, substrate) index.
 *
 * Integration shape, corrected after a load-time crash: this plugin must NOT provide the
 * `skills` service. `@deepseek-ai/dsh-skill` already owns that name, and
 * `@deepseek-ai/dsh-skill-filesystem` contributes through it. A provider registers with
 * `ctx.skills.registerProvider(factory)` and answers list()/get(), so the four index skills
 * appear beside the built-in filesystem provider instead of replacing the service.
 *
 * The index is the catalogue; the body is loaded from the compiled SKILL.md the index names, so
 * the seat reads exactly what the compile emitted and never parses SKILLS.md.
 */

import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { dirname, isAbsolute, join, resolve } from 'node:path';

export const name = 'helmcortex-skills-index';

// The service this plugin consumes. Declaring it is what orders the boot: cordis applies a group's
// entries through Promise.allSettled, so position in the insert list does not sequence anything. With
// inject declared, the fiber waits for @deepseek-ai/dsh-skill instead of racing it - and the guard in
// apply() becomes a genuine invariant rather than a coin flip.
export const inject = ['skills'];
export const SCHEMA = 'helmcortex.skills-index.v1';
export const PROVIDER_NAME = 'helmcortex-skills-index';
export const PROVIDER_SOURCE = 'custom';
export const BUNDLED_RANK = 600;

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

/** Floor entries always survive `only:`; naming one is a warning, never a removal. */
export function select(index, only) {
  const floor = index.entries.filter((entry) => entry.floor === true);
  const floorNames = new Set(floor.map((entry) => entry.name));
  const warnings = [];
  let offered = index.entries;
  if (Array.isArray(only) && only.length > 0) {
    const wanted = new Set(only);
    presentCheck: {
      const present = new Set(index.entries.map((entry) => entry.name));
      for (const wantedName of wanted) {
        if (floorNames.has(wantedName)) warnings.push(`"${wantedName}" is a floor entry and is offered regardless of only:`);
        if (!present.has(wantedName)) warnings.push(`"${wantedName}" named in only: is not in the index`);
      }
    }
    offered = index.entries.filter((entry) => wanted.has(entry.name) || entry.floor === true);
  }
  return { entries: offered, warnings };
}

function sha256OfFile(path) {
  try {
    return createHash('sha256').update(readFileSync(path)).digest('hex');
  } catch {
    return null;
  }
}

/** One candidate per offered entry: the registry merges these, it does not read bodies. */
export function candidatesFrom(index, { only, provider = PROVIDER_NAME } = {}) {
  const { entries, warnings } = select(index, only);
  const candidates = entries.map((entry) => ({
    name: entry.name,
    description: typeof entry.description === 'string' ? entry.description : '',
    ...(typeof entry.when_to_use === 'string' && entry.when_to_use ? { whenToUse: entry.when_to_use } : {}),
    invocation: {
      modelInvocable: entry.model_invocable !== false,
      userInvocable: entry.user_invocable !== false,
    },
    source: PROVIDER_SOURCE,
    provider,
    rank: BUNDLED_RANK,
    locator: { bodyPath: entry.body_path, bodySha256: entry.body_sha256 ?? null },
    path: entry.body_path,
  }));
  return { candidates, warnings };
}

export function workspaceOf(indexPath) {
  // The index sits at <workspace>/<substrate-dir>/skills/skills.index.v1.json, and every body_path
  // is relative to that workspace root. Deriving it here keeps the anchor in one place.
  if (typeof indexPath !== 'string' || indexPath === '') return undefined;
  return resolve(dirname(indexPath), '..', '..');
}

export function createProvider({ indexPath, sourcePath, only, workspace, provider = PROVIDER_NAME, log = () => console.warn } = {}) {
  const root = workspace ?? workspaceOf(indexPath);
  const resolveBody = (bodyPath) => (isAbsolute(bodyPath) ? bodyPath : join(root ?? '.', bodyPath));
  const logged = new Set();
  const once = (key, message) => { if (!logged.has(key)) { logged.add(key); log(message); } };

  function readIndex() {
    if (typeof indexPath !== 'string' || indexPath === '') {
      once('no-index', 'skills-index: no index path configured; provider contributes nothing');
      return null;
    }
    let text;
    try {
      text = readFileSync(indexPath, 'utf8');
    } catch {
      once('index-missing', `skills-index: cannot read ${indexPath}; provider contributes nothing`);
      return null;
    }
    const parsed = parseIndex(text);
    if (!parsed.ok) {
      once('index-bad', `skills-index: ${indexPath} is not usable (${parsed.reason}); provider contributes nothing`);
      return null;
    }
    return parsed.index;
  }

  function checkFreshness(index) {
    const recorded = index?.source?.sha256;
    if (typeof recorded !== 'string' || recorded === '') return;
    const live = sourcePath ? sha256OfFile(sourcePath) : null;
    if (live === null) {
      once('unverifiable', 'skills-index: source unverifiable');
      return;
    }
    if (live !== recorded) {
      once('stale:' + live, `skills-index: stale index - ${sourcePath} no longer matches the recorded sha256; serving the index anyway`);
    }
  }

  return {
    name: provider,
    async list() {
      try {
        const index = readIndex();
        if (index === null) return [];
        checkFreshness(index);
        const { candidates, warnings } = candidatesFrom(index, { only, provider });
        for (const warning of warnings) once('warn:' + warning, 'skills-index: ' + warning);
        return candidates;
      } catch (error) {
        once('list-failed', 'skills-index: list failed: ' + (error instanceof Error ? error.message : String(error)));
        return [];
      }
    },
    async get(candidate) {
      try {
        const bodyPath = candidate?.locator?.bodyPath;
        if (typeof bodyPath !== 'string' || bodyPath === '') return undefined;
        const absolute = resolveBody(bodyPath);
        const content = readFileSync(absolute, 'utf8');
        const expected = candidate?.locator?.bodySha256;
        if (typeof expected === 'string' && expected !== '') {
          const actual = createHash('sha256').update(content, 'utf8').digest('hex');
          if (actual !== expected) {
            once('body-drift:' + bodyPath, `skills-index: body no longer matches the index entry for ${candidate.name}; refusing to load it`);
            return undefined;
          }
        }
        return {
          name: candidate.name,
          description: candidate.description,
          ...(candidate.whenToUse ? { whenToUse: candidate.whenToUse } : {}),
          invocation: candidate.invocation,
          source: candidate.source,
          provider: candidate.provider,
          content,
          path: absolute,
        };
      } catch (error) {
        once('get-failed:' + String(candidate?.name), `skills-index: get failed for ${candidate?.name}: ${error instanceof Error ? error.message : String(error)}`);
        return undefined;
      }
    },
  };
}

/** Cordis plugin entry: register a PROVIDER on the existing service; never provide `skills`. */
export function apply(ctx, config = {}) {
  const provider = createProvider({
    indexPath: config.index,
    sourcePath: config.source,
    only: config.only,
    workspace: config.workspace,
    // Forwarded so a configured provider name or logger is not silently ignored.
    provider: config.provider,
    log: config.log,
  });
  const skills = ctx?.get ? ctx.get('skills') : ctx?.skills;
  if (!skills || typeof skills.registerProvider !== 'function') {
    throw new Error('helmcortex-skills-index: ctx.get(\'skills\').registerProvider is unavailable; '
      + '@deepseek-ai/dsh-skill must be loaded before this provider');
  }
  skills.registerProvider(() => provider);
  return provider;
}
