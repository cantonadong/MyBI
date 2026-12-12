// MyLab game-side reference. The server obtains assignment-spec through its trusted config channel.
export function bucket(salt, unit) {
  const bytes = new TextEncoder().encode(salt + ':' + unit);
  const view = new DataView(bytes.buffer);
  const rotate = (x, n) => (x << n) | (x >>> (32-n));
  const mix = k => Math.imul(rotate(Math.imul(k, 0xcc9e2d51), 15), 0x1b873593);
  let hash = 0, offset = 0;
  for (; offset + 4 <= bytes.length; offset += 4) {
    hash ^= mix(view.getUint32(offset, true));
    hash = Math.imul(rotate(hash, 13), 5) + 0xe6546b64;
  }
  let tail = 0;
  for (let i = bytes.length - 1; i >= offset; i--) tail = (tail << 8) | bytes[i];
  hash ^= mix(tail) ^ bytes.length;
  hash = Math.imul(hash ^ (hash >>> 16), 0x85ebca6b);
  hash = Math.imul(hash ^ (hash >>> 13), 0xc2b2ae35);
  return ((hash ^ (hash >>> 16)) >>> 0) % 10000;
}

export function assign(spec, layerName, unit, attrs = {}) {
  const result = { version: spec.version, revision: spec.revision, experiment: null, variant: null };
  if (bucket(spec.salt, unit) < spec.holdout) return result;
  const layer = spec.layers.find(item => item.name === layerName);
  if (!layer) return result;
  const value = bucket(layer.salt, unit);
  const contains = r => r.start <= value && value < r.end;
  const rule = layer.rules.find(contains);
  if (!rule?.active || !Object.entries(rule.targeting).every(([k, values]) => values.includes(String(attrs[k] ?? '')))) return result;
  return {...result, experiment: rule.key, variant: rule.ranges.find(contains).variant};
}
