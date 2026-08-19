/** A counted breakdown — years, venues, sources, coauthors — as a definition list. */
export function Breakdown({ title, counts, limit = 12 }: { title: string; counts: Record<string, number>; limit?: number }) {
  const entries = Object.entries(counts).slice(0, limit)
  if (entries.length === 0) return null
  return (
    <div className="breakdown">
      <h3>{title}</h3>
      <dl>
        {entries.map(([label, count]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd>{count}</dd>
          </div>
        ))}
      </dl>
    </div>
  )
}
