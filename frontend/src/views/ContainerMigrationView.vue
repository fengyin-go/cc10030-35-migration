<template>
  <section class="page" data-module="container-migration">
    <header class="page-head">
      <div>
        <h2>箱号迁移核对</h2>
        <p class="page-desc">
          旧文本箱号与封条仍可按原编号核对；迁移期把箱号关联到港区内明确的箱实体，
          新舱单凭封签迁移回执核对归属，重复导入同一份旧箱档不会产生第二份有效交付。
        </p>
      </div>
      <div class="page-actions">
        <span class="mode-chip" data-testid="migration-mode">当前模式：{{ modeLabel }}</span>
      </div>
    </header>

    <div class="stat-row">
      <article class="stat-card">
        <span class="stat-label">旧箱号文本</span>
        <strong class="stat-value">{{ counts.container }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">港区箱实体</span>
        <strong class="stat-value">{{ counts.container_entity }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">签封回执</span>
        <strong class="stat-value">{{ counts.seal_receipt }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">有效交付</span>
        <strong class="stat-value">{{ counts.delivery }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">旧档导入</span>
        <strong class="stat-value">{{ counts.legacy_import }}</strong>
      </article>
    </div>

    <section class="panel">
      <h3>迁移模式</h3>
      <p class="hint">
        双轨期新旧并行；新实体优先只走新版；回滚后仍保留旧单可办范围，旧凭证可回原申请补证。
      </p>
      <div class="inline-form">
        <label>
          <span>模式</span>
          <select v-model="selectedMode" data-testid="mode-select">
            <option value="dual">新旧双轨</option>
            <option value="new">新实体优先</option>
            <option value="legacy">回滚至旧版</option>
          </select>
        </label>
        <button class="btn primary" data-testid="switch-mode" type="button" @click="applyMode">
          切换模式
        </button>
      </div>
    </section>

    <section class="panel">
      <h3>旧档导入</h3>
      <p class="hint">
        粘贴一份旧箱档 JSON（可含文件指纹）。重复导入同一份旧档会被识别并跳过，
        不会生成第二份有效交付。
      </p>
      <form class="stack-form" @submit.prevent="submitLegacyArchive">
        <label>
          <span>来源文件</span>
          <input v-model="archiveForm.sourceFile" data-testid="archive-file" placeholder="legacy_2019.json" />
        </label>
        <label>
          <span>旧箱档 JSON</span>
          <textarea
            v-model="archiveForm.boxes"
            data-testid="archive-boxes"
            rows="5"
            placeholder='[{"箱号":"H17","封条编号":"S21","港区":"洋山港区","航段":"V-2024-118-SHA","原航次编号":"V-2024-118","卸货港":"上海港"}]'
          ></textarea>
        </label>
        <div class="inline-form">
          <label>
            <span>默认港区</span>
            <input v-model="archiveForm.yard" data-testid="archive-yard" placeholder="洋山港区" />
          </label>
          <label>
            <span>默认航段</span>
            <input v-model="archiveForm.leg" data-testid="archive-leg" placeholder="V-2024-118-SHA" />
          </label>
          <button class="btn primary" data-testid="submit-archive" type="submit">加载旧档</button>
        </div>
      </form>
    </section>

    <section class="panel">
      <h3>封签迁移回执</h3>
      <form class="inline-form" @submit.prevent="submitReceipt">
        <label>
          <span>箱号</span>
          <input v-model="receiptForm.containerNo" data-testid="receipt-container" placeholder="H17" />
        </label>
        <label>
          <span>封条编号</span>
          <input v-model="receiptForm.sealNo" data-testid="receipt-seal" placeholder="S21" />
        </label>
        <label>
          <span>港区</span>
          <input v-model="receiptForm.yard" data-testid="receipt-yard" placeholder="洋山港区" />
        </label>
        <label>
          <span>航段</span>
          <input v-model="receiptForm.leg" data-testid="receipt-leg" placeholder="V-2024-118-SHA" />
        </label>
        <button class="btn primary" data-testid="submit-receipt" type="submit">登记回执</button>
      </form>
      <table class="data-table">
        <thead>
          <tr>
            <th>回执编号</th><th>箱号</th><th>封条编号</th><th>港区</th><th>航段</th>
            <th>状态</th><th>原申请编号</th><th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in receipts" :key="String(row.id)" :data-testid="`receipt-${row.id}`">
            <td>{{ row.回执编号 }}</td>
            <td>{{ row.箱号 }}</td>
            <td>{{ row.封条编号 }}</td>
            <td>{{ row.港区 || '—' }}</td>
            <td>{{ row.航段 || '—' }}</td>
            <td>{{ row.status }}</td>
            <td>{{ row.原申请编号 }}</td>
            <td class="row-actions">
              <button class="link" type="button" data-testid="supplement-receipt" @click="supplement(row)">
                补证
              </button>
              <button class="link" type="button" @click="returnForSupplement(row)">退回补证</button>
            </td>
          </tr>
          <tr v-if="!receipts.length">
            <td colspan="8" class="empty-state">暂无签封回执</td>
          </tr>
        </tbody>
      </table>
    </section>

    <section class="panel">
      <h3>舱单核对与交付</h3>
      <form class="inline-form" @submit.prevent="verifyManifestSeals">
        <label>
          <span>舱单编号</span>
          <input v-model="manifestId" data-testid="manifest-id" placeholder="4" />
        </label>
        <button class="btn" data-testid="verify-manifest" type="submit">核对封签归属</button>
        <button class="btn primary" data-testid="deliver-manifest" type="button" @click="deliverByManifest">
          按舱单办理交付
        </button>
      </form>
      <p v-if="manifestSummary" class="hint" data-testid="manifest-summary">{{ manifestSummary }}</p>
      <table class="data-table">
        <thead>
          <tr><th>箱号</th><th>封条编号</th><th>港区</th><th>航段</th><th>箱实体编号</th><th>回执编号</th></tr>
        </thead>
        <tbody>
          <tr v-for="row in manifestEntities" :key="`${row.箱号}-${row.封条编号}`">
            <td>{{ row.箱号 }}</td>
            <td>{{ row.封条编号 }}</td>
            <td>{{ row.港区 }}</td>
            <td>{{ row.航段 }}</td>
            <td>{{ row.箱实体编号 }}</td>
            <td>{{ row.回执编号 }}</td>
          </tr>
          <tr v-if="!manifestEntities.length">
            <td colspan="6" class="empty-state">尚未核对舱单箱实体归属</td>
          </tr>
        </tbody>
      </table>
    </section>

    <section class="panel">
      <h3>有效交付</h3>
      <table class="data-table">
        <thead>
          <tr><th>箱号</th><th>封条编号</th><th>港区</th><th>航段</th><th>来源</th><th>舱单编号</th><th>状态</th></tr>
        </thead>
        <tbody>
          <tr v-for="row in deliveries" :key="String(row.id)" :data-testid="`delivery-${row.id}`">
            <td>{{ row.箱号 }}</td>
            <td>{{ row.封条编号 }}</td>
            <td>{{ row.港区 }}</td>
            <td>{{ row.航段 }}</td>
            <td>{{ row.来源 }}</td>
            <td>{{ row.舱单编号 }}</td>
            <td>{{ row.status }}</td>
          </tr>
          <tr v-if="!deliveries.length">
            <td colspan="7" class="empty-state">暂无交付记录</td>
          </tr>
        </tbody>
      </table>
    </section>

    <footer class="page-foot">
      <span data-testid="migration-message">{{ message }}</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  deliverManifest,
  importLegacyArchive,
  listDeliveries,
  listReceipts,
  loadMigrationStatus,
  registerSealReceipt,
  returnReceipt,
  supplementReceipt,
  switchMigrationMode,
  verifyManifest,
  type MigrationMode,
  type MigrationRow,
} from '@/api/container-migration'

const mode = ref<MigrationMode>('dual')
const selectedMode = ref<MigrationMode>('dual')
const counts = ref({ container: 0, container_entity: 0, seal_receipt: 0, delivery: 0, legacy_import: 0 })
const receipts = ref<MigrationRow[]>([])
const deliveries = ref<MigrationRow[]>([])
const manifestEntities = ref<MigrationRow[]>([])
const manifestSummary = ref('')
const manifestId = ref('4')
const message = ref('')
const errorMessage = ref('')

const archiveForm = ref({ sourceFile: 'legacy_2019.json', boxes: '', yard: '洋山港区', leg: 'V-2024-118-SHA' })
const receiptForm = ref({ containerNo: 'H17', sealNo: 'S21', yard: '洋山港区', leg: 'V-2024-118-SHA' })

const modeLabels: Record<MigrationMode, string> = {
  dual: '新旧双轨',
  new: '新实体优先',
  legacy: '回滚至旧版',
}
const modeLabel = computed(() => modeLabels[mode.value])

function report(text: string, ok = true) {
  if (ok) {
    message.value = text
    errorMessage.value = ''
  } else {
    errorMessage.value = text
  }
}

async function refresh() {
  const status = await loadMigrationStatus()
  mode.value = status.mode
  selectedMode.value = status.mode
  counts.value = status.counts
  receipts.value = await listReceipts()
  deliveries.value = await listDeliveries({ status: '有效' })
}

async function applyMode() {
  try {
    const result = await switchMigrationMode(selectedMode.value)
    report(result.message, result.ok)
    await refresh()
  } catch (error) {
    report(error instanceof Error ? error.message : '切换模式失败', false)
  }
}

async function submitLegacyArchive() {
  try {
    let boxes: unknown
    try {
      boxes = JSON.parse(archiveForm.value.boxes || '[]')
    } catch {
      throw new Error('旧箱档 JSON 格式不正确')
    }
    const result = await importLegacyArchive({
      来源文件: archiveForm.value.sourceFile,
      箱档: boxes,
      港区: archiveForm.value.yard,
      航段: archiveForm.value.leg,
    })
    report(result.message, result.ok)
    await refresh()
  } catch (error) {
    report(error instanceof Error ? error.message : '旧档导入失败', false)
  }
}

async function submitReceipt() {
  try {
    const result = await registerSealReceipt({
      箱号: receiptForm.value.containerNo,
      封条编号: receiptForm.value.sealNo,
      港区: receiptForm.value.yard,
      航段: receiptForm.value.leg,
      来源: '旧封条补报',
    })
    report(result.message, result.ok)
    await refresh()
  } catch (error) {
    report(error instanceof Error ? error.message : '回执登记失败', false)
  }
}

async function supplement(row: MigrationRow) {
  try {
    const result = await supplementReceipt(Number(row.id), {
      箱号: row.箱号,
      封条编号: row.封条编号,
      港区: receiptForm.value.yard,
      航段: receiptForm.value.leg,
    })
    report(result.message, result.ok)
    await refresh()
  } catch (error) {
    report(error instanceof Error ? error.message : '补证失败', false)
  }
}

async function returnForSupplement(row: MigrationRow) {
  try {
    const result = await returnReceipt(Number(row.id))
    report(result.message, result.ok)
    await refresh()
  } catch (error) {
    report(error instanceof Error ? error.message : '退回失败', false)
  }
}

async function verifyManifestSeals() {
  try {
    const result = await verifyManifest(Number(manifestId.value))
    const entry = Array.isArray(result.entry) ? result.entry[0] : result.entry
    manifestEntities.value = (entry?.['箱实体'] as unknown as MigrationRow[]) ?? []
    manifestSummary.value = result.message
    report(result.message, result.ok)
  } catch (error) {
    report(error instanceof Error ? error.message : '核对失败', false)
  }
}

async function deliverByManifest() {
  try {
    const result = await deliverManifest(Number(manifestId.value), {})
    report(result.message, result.ok)
    await refresh()
  } catch (error) {
    report(error instanceof Error ? error.message : '交付失败', false)
  }
}

onMounted(async () => {
  try {
    await refresh()
  } catch (error) {
    report(error instanceof Error ? error.message : '迁移状态读取失败', false)
  }
})

</script>
