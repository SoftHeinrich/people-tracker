import { useEffect, useState } from 'react'
import { ApiError, get } from './api'

export interface Loaded<T> {
  data: T | null
  error: string | null
  loading: boolean
}

/** One request per dependency change, with the last response winning. */
export function useApi<T>(path: string | null, params: Record<string, string | number | undefined> = {}): Loaded<T> {
  const key = `${path}|${JSON.stringify(params)}`
  const [state, setState] = useState<Loaded<T>>({ data: null, error: null, loading: path !== null })

  useEffect(() => {
    if (path === null) return
    let current = true
    setState((previous) => ({ ...previous, loading: true, error: null }))
    get<T>(path, params)
      .then((data) => current && setState({ data, error: null, loading: false }))
      .catch((error: unknown) =>
        current &&
        setState({
          data: null,
          loading: false,
          error: error instanceof ApiError ? error.message : String(error),
        }),
      )
    return () => {
      current = false
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key])

  return state
}
