// Notebook document ids are 12 lowercase hex characters. Models occasionally
// shorten a note tool's `/co-writer/<id>` URL to the bare id (and older notes
// already contain such links), which used to land on a 404. A root-level path
// of exactly that shape can only be a note link, so normalise it.
const BARE_NOTE_HREF_REGEX = /^\/?([0-9a-f]{12})(?=$|[?#])/i;

export function normalizeNoteHref(value: string): string {
  const match = BARE_NOTE_HREF_REGEX.exec(value);
  if (!match) return value;
  return `/co-writer/${match[1].toLowerCase()}${value.slice(match[0].length)}`;
}
