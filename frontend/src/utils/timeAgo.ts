const UNITS: [Intl.RelativeTimeFormatUnit, number][] = [
  ['year', 31_536_000],
  ['month', 2_592_000],
  ['day', 86_400],
  ['hour', 3_600],
  ['minute', 60],
]
const format = new Intl.RelativeTimeFormat('en', { numeric: 'auto' })

/** "3 hours ago", from a time SQLite wrote (UTC, with no zone in the text). */
export function timeAgo(sqliteUtc: string, now = Date.now()): string {
  const at = Date.parse(`${sqliteUtc.replace(' ', 'T')}Z`)
  if (Number.isNaN(at)) return sqliteUtc
  const seconds = Math.max(0, (now - at) / 1000)
  const unit = UNITS.find(([, size]) => seconds >= size)
  return unit ? format.format(-Math.floor(seconds / unit[1]), unit[0]) : 'just now'
}
