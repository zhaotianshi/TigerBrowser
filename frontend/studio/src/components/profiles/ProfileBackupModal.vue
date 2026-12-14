<script setup lang="ts">
import { ref } from 'vue'
import Button from '../common/Button.vue'
import Modal from '../common/Modal.vue'
import { useAuthStore } from '../../stores/auth'
import { useProfilesStore } from '../../stores/profiles'
import { useProxiesStore } from '../../stores/proxies'
import { useNotificationStore } from '../../stores/notification'
import { apiExportProfile, apiImportProfile } from '../../api/profiles'
import { downloadBlob } from '../../utils/download'
import type { ProfileSummary } from '../../types/profile'

const props = defineProps<{ profile: ProfileSummary | null }>()
const emit = defineEmits<{ close: [] }>()
const auth = useAuthStore()
const proxies = useProxiesStore()
const profiles = useProfilesStore()
const notification = useNotificationStore()
const target = ref('')
const proxyId = ref('')
const selectedFile = ref<File>()
const busy = ref(false)
const error = ref('')

function close() {
  if (!busy.value) emit('close')
}

function selectFile(event: Event) {
  selectedFile.value = (event.target as HTMLInputElement).files?.[0]
}

async function transfer() {
  const profile = props.profile
  const file = selectedFile.value
  if (busy.value || (profile ? !target.value.trim() : !file)) return
  busy.value = true
  error.value = ''
  try {
    if (profile) {
      const archive = await apiExportProfile(profile.id, profile.revision, target.value.trim())
      downloadBlob(archive, 'studio-' + profile.id + '.cfxprofile')
      notification.success('已导出备份。确认目标环境可用后，可在归档列表删除来源。')
    } else if (file) {
      await apiImportProfile(file, proxyId.value)
      notification.success('环境已导入，请启动并检查网站登录。')
    }
    await profiles.fetchProfiles()
    emit('close')
  } catch (err) {
    error.value = err instanceof Error ? err.message : '环境传输失败'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Modal
    :model-value="true"
    :title="profile ? '导出环境备份' : '导入环境备份'"
    :show-close="!busy"
    @update:model-value="close"
  >
    <form id="profile-backup-form" class="profile-backup-form" @submit.prevent="transfer">
      <template v-if="profile">
        <p>{{ profile.name }} 导出后会停止在此服务器启动，并移入归档。确认目标可用后，可删除来源。</p>
        <label>目标工作区 ID
          <input v-model="target" :disabled="busy" required spellcheck="false" autocomplete="off" />
        </label>
        <p>在目标服务器打开「导入环境备份」即可查看工作区 ID。</p>
      </template>
      <template v-else>
        <label>本机工作区 ID
          <input :value="auth.session?.workspace_id" readonly @focus="($event.target as HTMLInputElement).select()" />
        </label>
        <label>备份文件
          <input type="file" accept=".cfxprofile" :disabled="busy" required @change="selectFile" />
        </label>
        <label>目标代理
          <select v-model="proxyId" :disabled="busy">
            <option value="">无代理</option>
            <option v-for="proxy in proxies.proxies" :key="proxy.id" :value="proxy.id">{{ proxy.name }}</option>
          </select>
        </label>
        <p>原环境使用过绑定代理时，须选择目标服务器上的代理。</p>
      </template>
      <p v-if="error" class="profile-backup-error" role="alert">{{ error }}</p>
    </form>

    <template #footer>
      <Button variant="ghost" :disabled="busy" @click="close">取消</Button>
      <Button variant="primary" type="submit" form="profile-backup-form" :loading="busy"
        :disabled="profile ? !target.trim() : !selectedFile">
        {{ profile ? '导出并归档来源' : '导入环境' }}
      </Button>
    </template>
  </Modal>
</template>

<style scoped>
.profile-backup-form {
  display: grid;
  gap: 14px;
}

.profile-backup-form label {
  display: grid;
  gap: 6px;
}

.profile-backup-form input,
.profile-backup-form select {
  width: 100%;
}

.profile-backup-error {
  color: var(--color-danger);
}
</style>
