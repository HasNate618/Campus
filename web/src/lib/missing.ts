/** Material Brightspace no longer lists is flagged by sync (missing_since),
 * never deleted: the file stays on disk, in the index and openable here. */

export interface MissingFlag {
  missing_since?: string | null
}

export const MISSING_LABEL = 'removed in Brightspace'

export function isMissingLms(item: MissingFlag | null | undefined): boolean {
  return Boolean(item?.missing_since)
}

export function missingTitle(name: string): string {
  return `${name} was removed in Brightspace — it is kept here for reference`
}
