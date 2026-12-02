// GET a paginated list endpoint page by page until it is exhausted.
// List endpoints default to 50 rows per page, so a plain GET silently drops everything after row 50.
const PAGE_SIZE = 500; // the backend's maximum `limit`
const MAX_PAGES = 100; // safety stop: 50,000 rows

export async function fetchAllPages(axios, url, params = {}) {
  const all = [];
  for (let page = 1; page <= MAX_PAGES; page++) {
    const res = await axios.get(url, { params: { ...params, page, limit: PAGE_SIZE } });
    const rows = Array.isArray(res.data) ? res.data : [];
    all.push(...rows);
    if (rows.length < PAGE_SIZE) break;
  }
  return all;
}
