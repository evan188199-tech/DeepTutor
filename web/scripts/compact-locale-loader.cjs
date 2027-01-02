// English uses the displayed copy as most translation keys. Store those
// strings once in the bundle, while keeping the authored JSON and the runtime
// resource dictionary unchanged (including explicit translations).
module.exports = function compactLocaleLoader(source) {
  this.cacheable?.();
  const identities = new Map();
  const translations = [];
  for (const [key, value] of Object.entries(JSON.parse(source))) {
    if (key !== value) {
      translations.push([key, value]);
      continue;
    }
    // Share common first words, preserving their exact whitespace and casing.
    const split = key.indexOf(" ") + 1;
    const prefix = key.slice(0, split);
    if (!identities.has(prefix)) identities.set(prefix, []);
    identities.get(prefix).push(key.slice(split));
  }
  return `module.exports = Object.fromEntries([
    ...${JSON.stringify([...identities])}.flatMap(([prefix, suffixes]) =>
      suffixes.map(suffix => {
        const key = prefix + suffix;
        return [key, key];
      })
    ),
    ...${JSON.stringify(translations)}
  ]);`;
};
