export function Loading() {
  return <p className="status">Loading…</p>
}

/** An error is shown as what the server said, not as a shrug. */
export function Failed({ message }: { message: string }) {
  return <p className="status error">{message}</p>
}
