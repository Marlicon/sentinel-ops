import { createPinia } from 'pinia'
import { createApp } from 'vue'

import { setUnauthorizedHandler } from './api/client'
import App from './App.vue'
import { router } from './router'
import './styles/main.css'

setUnauthorizedHandler(() => {
  if (window.location.pathname === '/login') return
  const redirect = encodeURIComponent(`${window.location.pathname}${window.location.search}`)
  window.location.assign(`/login?redirect=${redirect}`)
})

createApp(App).use(createPinia()).use(router).mount('#app')
