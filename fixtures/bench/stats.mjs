const sorted = (values) => [...values].sort((a, b) => a - b)

export function median(values) {
  const list = sorted(values)
  const middle = list.length >> 1
  return list.length % 2 ? list[middle] : (list[middle - 1] + list[middle]) / 2
}

// Nearest rank: always a value that was measured. With fewer than 20 samples it is the largest one.
export const p95 = (values) => sorted(values)[Math.ceil(values.length * 0.95) - 1]
