/** 箱号迁移接口封装：旧档导入、封签回执、箱实体、交付与迁移模式。 */
import { request } from './client'

export type MigrationMode = 'dual' | 'new' | 'legacy'

export type MigrationStatus = {
  mode: MigrationMode
  legacy_loaded: boolean
  loaded_at: string
  switched_at?: string
  counts: {
    container: number
    container_entity: number
    seal_receipt: number
    delivery: number
    legacy_import: number
  }
}

export type MigrationRow = Record<string, string | number | boolean | null | undefined>

export type MigrationResult<T = MigrationRow> = {
  ok: boolean
  message: string
  entry: T | T[] | null
}

async function postJson<T>(path: string, body: unknown): Promise<MigrationResult<T>> {
  const response = await request(path, { method: 'POST', body: JSON.stringify(body) })
  return (await response.json()) as MigrationResult<T>
}

async function getJson<T>(path: string): Promise<T> {
  const response = await request(path)
  if (!response.ok) throw new Error(`接口返回 ${response.status}`)
  return (await response.json()) as T
}

export function loadMigrationStatus(): Promise<MigrationStatus> {
  return getJson<MigrationStatus>('/api/container-migration/status')
}

export function switchMigrationMode(mode: MigrationMode): Promise<MigrationResult> {
  return postJson('/api/container-migration/mode', { values: { mode } })
}

export function importLegacyArchive(values: Record<string, unknown>): Promise<MigrationResult> {
  return postJson('/api/container-migration/legacy-import', { values })
}

export async function listEntities(containerNo = ''): Promise<MigrationRow[]> {
  const query = new URLSearchParams(containerNo ? { 箱号: containerNo } : {}).toString()
  const payload = await getJson<{ items: MigrationRow[] }>(`/api/container-migration/entities?${query}`)
  return payload.items
}

export async function listReceipts(containerNo = '', status = ''): Promise<MigrationRow[]> {
  const params: Record<string, string> = {}
  if (containerNo) params['箱号'] = containerNo
  if (status) params.status = status
  const query = new URLSearchParams(params).toString()
  const payload = await getJson<{ items: MigrationRow[] }>(`/api/container-migration/receipts?${query}`)
  return payload.items
}

export function registerSealReceipt(values: Record<string, unknown>): Promise<MigrationResult> {
  return postJson('/api/container-migration/receipts', { values })
}

export function supplementReceipt(id: number, values: Record<string, unknown>): Promise<MigrationResult> {
  return postJson(`/api/container-migration/receipts/${id}/supplement`, { values })
}

export function returnReceipt(id: number): Promise<MigrationResult> {
  return postJson(`/api/container-migration/receipts/${id}/return`, {})
}

export async function listDeliveries(params: Record<string, string> = {}): Promise<MigrationRow[]> {
  const query = new URLSearchParams(params).toString()
  const payload = await getJson<{ items: MigrationRow[] }>(`/api/container-migration/deliveries?${query}`)
  return payload.items
}

export function restoreLegacyIdentity(containerNo: string, sealNo = ''): Promise<MigrationRow> {
  const params = new URLSearchParams({ 箱号: containerNo })
  if (sealNo) params.set('封条编号', sealNo)
  return getJson<MigrationRow>(`/api/container-migration/legacy-identity?${params.toString()}`)
}

export function verifyManifest(manifestId: number): Promise<MigrationResult> {
  return postJson(`/api/container-migration/manifests/${manifestId}/verify`, {})
}

export function deliverManifest(manifestId: number, values: Record<string, unknown> = {}): Promise<MigrationResult> {
  return postJson(`/api/container-migration/manifests/${manifestId}/deliver`, { values })
}
