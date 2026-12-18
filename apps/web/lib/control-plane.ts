/** An address only the console's own network can resolve ("api:8000", the compose service): it
 *  names no environment a person could tell apart, so the rail shows nothing rather than it. */
export function isInternalPlane(url: string): boolean {
  try {
    const host = new URL(url).hostname;
    return !host.includes(".") && !host.includes(":") && host !== "localhost" && !host.startsWith("[");
  } catch {
    return false;
  }
}
