interface TransferTeam {
  id: string
  currentLeagueId?: string
}

/** Club transfers must not use national selections or internal test teams. */
export function isTransferClubTeam(
  team: TransferTeam,
  competitionTypes: ReadonlyMap<string, string>,
): boolean {
  const type = competitionTypes.get(team.currentLeagueId || '')
  if (type === 'national' || type === 'test') return false
  // Internal placeholder IDs observed in teams, with no real club competition.
  if (/^TEST\d*$/i.test(team.id) || ['0', '0000'].includes(team.id) || team.currentLeagueId === '000') return false
  // Legacy clubs can reference competitions absent from leagues (e.g. UCLRBS).
  return true
}
