import { Filter, FrappeConfig, FrappeContext, SWRConfiguration, useSWR } from "frappe-react-sdk"
import { useContext } from "react"

/** Count of documents matching `filters`, read from the REST v2 count route. */
export const useDocCount = <T = unknown>(doctype: string, filters: Filter<T>[], options?: SWRConfiguration) => {

    const { app } = useContext(FrappeContext) as FrappeConfig

    const path = `/api/v2/doctype/${encodeURIComponent(doctype)}/count`
    const params = { filters: JSON.stringify(filters) }

    return useSWR<number>(`${path}?${new URLSearchParams(params)}`, () => app.axios.get(path, { params }).then((response) => response.data.data), options)
}
