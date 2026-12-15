<script setup lang="ts">
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { DB_TYPES } from '@/api/instances'

const route = useRoute()
const router = useRouter()

const TYPE_ROUTE_NAMES: Record<string, string> = {
  oracle: 'instances-oracle',
  mysql: 'instances-mysql',
  postgresql: 'instances-postgresql',
  sqlserver: 'instances-sqlserver',
}

/** 子 Tab 与子路由双向绑定：路由是唯一事实源（直进 URL / 浏览器后退时高亮自动跟随） */
const activeTab = computed({
  get: () => (typeof route.name === 'string' ? route.name : 'instances-oracle'),
  set: (name: string | number) => {
    const target = String(name)
    if (route.name !== target) {
      router.push({ name: target })
    }
  },
})

const tabs = DB_TYPES.map((item) => ({
  label: item.label,
  name: TYPE_ROUTE_NAMES[item.value],
}))
</script>

<template>
  <div class="instances-module">
    <div class="module-tabs">
      <el-tabs v-model="activeTab" data-test="instances-tabs">
        <el-tab-pane v-for="tab in tabs" :key="tab.name" :label="tab.label" :name="tab.name" />
      </el-tabs>
    </div>
    <RouterView />
  </div>
</template>

<style scoped>
.module-tabs {
  padding: 10px 20px 0;
}

.module-tabs :deep(.el-tabs__header) {
  margin-bottom: 0;
}
</style>
