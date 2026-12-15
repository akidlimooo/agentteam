<script setup lang="ts">
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { DB_TYPES, TYPE_LABELS, type DBType } from '@/api/assets'

const route = useRoute()
const router = useRouter()

/** 类型 -> 子路由 name（路由为唯一事实源） */
const TYPE_ROUTE_NAMES: Record<DBType, string> = {
  oracle: 'assets-oracle',
  mysql: 'assets-mysql',
  postgresql: 'assets-postgresql',
  sqlserver: 'assets-sqlserver',
}

const activeTab = computed({
  get: () => {
    const matched = Object.values(TYPE_ROUTE_NAMES).find((name) => name === route.name)
    return matched || TYPE_ROUTE_NAMES.oracle
  },
  set: (name: string | number) => {
    const target = String(name)
    if (route.name !== target) {
      router.push({ name: target })
    }
  },
})
</script>

<template>
  <div class="assets-module">
    <div class="module-tabs">
      <el-tabs v-model="activeTab" data-test="assets-tabs">
        <el-tab-pane
          v-for="dbType in DB_TYPES"
          :key="dbType"
          :label="TYPE_LABELS[dbType]"
          :name="TYPE_ROUTE_NAMES[dbType]"
        />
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
