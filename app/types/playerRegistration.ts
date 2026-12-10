export interface PlayerRegistration {
  leagueId: string
  seasonId: string
  teamId: string
  matchId: string
  kind: 'NEW' | 'YOUTH' | 'TRANSFER' | 'LOAN'
  name: string
  nameEn: string
  nameFull: string
  birth: string
  nation: string
  no: string
  pos: 'GK' | 'DF' | 'MF' | 'FW'
  foot: '' | 'L' | 'R' | 'B'
  height: number | null
  fromDate: string
  sourceUrl: string
  note: string
}

export function emptyPlayerRegistration(): PlayerRegistration {
  return { leagueId: '', seasonId: '', teamId: '', matchId: '', kind: 'YOUTH', name: '', nameEn: '', nameFull: '',
    birth: '', nation: '', no: '', pos: 'MF', foot: '', height: null, fromDate: '', sourceUrl: '', note: '' }
}

export interface PlayerRegistrationRequest {
  id: string
  payload: PlayerRegistration | PlayerNumberChange
  requestType?: 'REGISTRATION' | 'NUMBER_CHANGE'
  playerName?: string
  status: 'pending' | 'approved'
  version: number
  requestedBy: string
  requestedName: string
  teamName: string
  leagueName: string
  playerId?: string
  createdAt?: string
  reviewedAt?: string
  excelCompletedAt?: string
}

export interface PlayerNumberChange {
  leagueId: string
  seasonId: string
  teamId: string
  playerId: string
  contractId: string
  currentNo: string
  newNo: string
  changeDate: string
}

export function emptyPlayerNumberChange(): PlayerNumberChange {
  return { leagueId: '', seasonId: '', teamId: '', playerId: '', contractId: '', currentNo: '', newNo: '', changeDate: '' }
}
