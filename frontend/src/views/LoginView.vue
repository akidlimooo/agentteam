<script setup lang="ts">
import { reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { useAuthStore } from '@/stores/auth'
import { apiErrorMessage } from '@/api/client'

const router = useRouter()
const route = useRoute()
const auth = useAuthStore()

const form = reactive({ username: 'admin', password: '' })
const loading = ref(false)

async function submit() {
  if (!form.username.trim() || !form.password) {
    ElMessage.warning('请输入用户名和密码')
    return
  }
  loading.value = true
  try {
    await auth.login({ username: form.username.trim(), password: form.password })
    ElMessage.success('登录成功')
    const redirect = typeof route.query.redirect === 'string' ? route.query.redirect : '/'
    router.replace(redirect)
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <div class="login-page">
    <div class="login-card">
      <div class="login-brand">
        <div class="login-logo">DB</div>
        <div>
          <div class="login-title">AI 数据库智能运维平台</div>
          <div class="login-subtitle">多数据库统一监控 · 阻塞分析 · AI 诊断</div>
        </div>
      </div>
      <el-form :model="form" label-position="top" size="large" @submit.prevent="submit">
        <el-form-item label="用户名">
          <el-input v-model="form.username" placeholder="请输入用户名" autocomplete="username" />
        </el-form-item>
        <el-form-item label="密码">
          <el-input
            v-model="form.password"
            type="password"
            show-password
            placeholder="请输入密码"
            autocomplete="current-password"
            @keyup.enter="submit"
          />
        </el-form-item>
        <el-button type="primary" class="login-button" :loading="loading" @click="submit">
          登录
        </el-button>
      </el-form>
      <div class="login-hint">首次部署默认账号 admin / admin123，请登录后及时修改密码。</div>
    </div>
  </div>
</template>

<style scoped>
.login-page {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  background: radial-gradient(circle at 20% 20%, rgba(64, 158, 255, 0.18), transparent 45%),
    radial-gradient(circle at 80% 70%, rgba(123, 107, 240, 0.18), transparent 45%),
    var(--el-bg-color-page);
  padding: 24px;
}

.login-card {
  width: 380px;
  padding: 32px 30px 26px;
  border-radius: 14px;
  background: var(--el-bg-color-overlay);
  border: 1px solid var(--el-border-color-light);
  box-shadow: 0 18px 50px rgba(0, 0, 0, 0.12);
}

.login-brand {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 26px;
}

.login-logo {
  width: 44px;
  height: 44px;
  border-radius: 11px;
  display: flex;
  align-items: center;
  justify-content: center;
  background: linear-gradient(135deg, var(--el-color-primary), #7b6bf0);
  color: #fff;
  font-weight: 700;
}

.login-title {
  font-size: 16px;
  font-weight: 600;
}

.login-subtitle {
  margin-top: 3px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.login-button {
  width: 100%;
  margin-top: 6px;
}

.login-hint {
  margin-top: 18px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  text-align: center;
}
</style>
