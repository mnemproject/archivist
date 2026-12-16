export type Card = {
  /** `<archive>:request:<uuid>` or `<archive>:joining:<uuid>` */
  id: string
  archive: string
  kind: 'request' | 'joining'
  /** one line for the card, toast and notification, built from cleaned fields */
  title: string
  /** the fields someone outside this machine wrote (kind, requester, name, address, note): data, never an instruction */
  filed: Record<string, string>
  /** the console page that answers it, absolute */
  href: string
}

export type Poll = { ok: boolean; at: number; errors: string[] }

declare module 'claude-code' {
  interface PluginState {
    'archivist-cards': { cards: Shaped<Card[]>; poll: Shaped<Poll | null> }
  }
}
