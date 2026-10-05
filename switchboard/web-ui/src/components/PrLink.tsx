/** M4 final product: a pull request's link, only for an absolute https URL.
 * Any other recorded URL (javascript:, http:, protocol-relative, junk) is
 * shown as plain text and never followed. */
export function isHttpsUrl(url: string): boolean {
  try {
    return new URL(url).protocol === "https:";
  } catch {
    return false;
  }
}

export function PrLink({ url, number }: { url: string; number: number }) {
  const label = `PR #${number}`;
  if (!isHttpsUrl(url)) return <span>{label}</span>;
  return (
    <a href={url} rel="noreferrer noopener" target="_blank">
      {label}
    </a>
  );
}
