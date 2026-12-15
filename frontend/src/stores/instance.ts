import { defineStore } from 'pinia'
import { instancesApi, type Instance } from '@/api/instances'

export const useInstanceStore = defineStore('instance', {
  state: () => ({
    instances: [] as Instance[],
    current: null as Instance | null,
    loading: false,
  }),
  getters: {
    byId: (state) => (id: number) => state.instances.find((item) => item.id === id) ?? null,
  },
  actions: {
    async fetchAll() {
      this.loading = true
      try {
        const { data } = await instancesApi.list()
        this.instances = data
        return data
      } finally {
        this.loading = false
      }
    },
    async fetchOne(id: number) {
      const { data } = await instancesApi.get(id)
      this.current = data
      return data
    },
    upsert(instance: Instance) {
      const index = this.instances.findIndex((item) => item.id === instance.id)
      if (index >= 0) {
        this.instances.splice(index, 1, instance)
      } else {
        this.instances.push(instance)
      }
    },
  },
})
