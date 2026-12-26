const shelf = document.querySelector<HTMLUListElement>('#shelf');
const query = document.querySelector<HTMLInputElement>('#query');
const entries = [
  { label: 'Caddy', url: 'about:blank' },
  { label: 'Help', url: 'about:blank' },
];
if (shelf) {
  for (const entry of entries) {
    const item = document.createElement('li');
    const link = document.createElement('a');
    link.href = entry.url;
    link.textContent = entry.label;
    item.append(link);
    shelf.append(item);
  }
}
if (query) {
  query.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      const text = query.value.trim();
      if (text && typeof browser !== 'undefined') {
        void browser.tabs.update({ url: text.includes('://') ? text : `https://example.invalid/?q=${encodeURIComponent(text)}` });
      }
    }
  });
}
