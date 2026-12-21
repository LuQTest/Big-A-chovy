import { createApp } from 'vue';
import { createPinia } from 'pinia';
import { createRouter, createWebHistory } from 'vue-router';
import { useDesk, usePrefs } from './stores/workspace';
import AppShell from './AppShell.vue';
import Lists from './views/Lists.vue';
const Sources = () => import('./views/Sources.vue');
const Settings = () => import('./views/Settings.vue');
const Legacy = () => import('./views/Legacy.vue');
import './theme.css';

const app = createApp(AppShell).use(createPinia());
const modules = {
  radar: Lists,
  market: Lists,
  sectors: Lists,
  focus: Lists,
  watchlist: Lists,
  sources: Sources,
  settings: Settings,
  legacy: Legacy,
};
const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    ...Object.entries(modules).map(([name, component]) => ({ path: '/' + name, name, component })),
    {
      path: '/:pathMatch(.*)*',
      redirect: (to) => {
        const page = to.hash.replace(/^#\/?/, '');
        const home = usePrefs().prefs.home;
        return (
          '/' +
          (Object.hasOwn(modules, page)
            ? page
            : to.path.startsWith('/funds')
              ? 'market'
              : to.path.startsWith('/screen')
                ? 'legacy'
                : Object.hasOwn(modules, home)
                  ? home
                  : 'radar')
        );
      },
    },
  ],
});
router.afterEach((to, from) => {
  if (to.name === 'legacy' && from.name && from.name !== 'legacy')
    useDesk().previous = String(from.name);
});
app.use(router);
router.isReady().then(() => app.mount('#app'));
