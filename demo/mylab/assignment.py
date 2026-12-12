"""MurmurHash3 x86 32, UTF-8, seed 0. For game servers without native mmh3."""
def bucket(salt, unit):
    data = (salt + ':' + str(unit)).encode('utf-8')
    mask = (1 << 32) - 1
    def rotate(value, count):
        return ((value << count) | (value >> (32-count))) & mask
    h = 0
    for i in range(0, len(data), 4):
        block = data[i:i+4]
        k = int.from_bytes(block, 'little') * 0xcc9e2d51 & mask
        h ^= rotate(k, 15) * 0x1b873593 & mask
        if len(block) == 4:
            h = (rotate(h, 13) * 5 + 0xe6546b64) & mask
    h ^= len(data)
    h = (h ^ (h >> 16)) * 0x85ebca6b & mask
    h = (h ^ (h >> 13)) * 0xc2b2ae35 & mask
    return (h ^ (h >> 16)) % 10000
