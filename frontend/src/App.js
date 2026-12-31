// 应用外壳：左侧目录（教学 / 题库与批改 / 系统）+ 内容区 + 消息提示。
// 2026-12-31 按「静室 · 排印优先」（B 方案）改：侧栏 176px 透明、像书的目录；
// 每个入口一个 16px 线性图标；收起时只留图标列（状态点不消失）。
import { onMounted, ref } from 'vue';
import { loadCurricula, loadDims, loadStudents, state, toasts } from './store.js';

const NAV_KEY = 'shike.navCollapsed';

export default {
  name: 'App',
  setup() {
    // 侧栏可收起：小屏幕上腾地方。状态存在本机，刷新后保持原样。
    const navCollapsed = ref(localStorage.getItem(NAV_KEY) === '1');
    function toggleNav() {
      navCollapsed.value = !navCollapsed.value;
      try { localStorage.setItem(NAV_KEY, navCollapsed.value ? '1' : '0'); } catch (e) { /* 无痕模式等，忽略 */ }
    }

    onMounted(() => {
      // 体系与能力维度是全站共用的基础数据，启动时各取一次。
      // 学生列表也要取 —— 侧栏的「共 N 位学生」读的是它，
      // 不取的话在工作台页永远显示 0，直到进过一次学生页才刷新。
      loadCurricula().catch(() => {});
      loadDims().catch(() => {});
      loadStudents().catch(() => {});
    });
    return { toasts, state, navCollapsed, toggleNav };
  },
  template: `
  <div class="layout" :class="{ 'nav-collapsed': navCollapsed }">
    <aside class="sidebar">
      <div class="sb-top">
        <router-link to="/" class="brand">
          <span class="brand-mark">拾</span>
          <span class="brand-text">
            <span class="name">拾课</span>
            <span class="en">SHIKE</span>
          </span>
        </router-link>
        <button class="nav-toggle" @click="toggleNav"
                :title="navCollapsed ? '展开侧栏' : '收起侧栏'"
                :aria-label="navCollapsed ? '展开侧栏' : '收起侧栏'">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M11 7l-5 5 5 5"/><path d="M17 7l-5 5 5 5"/></svg>
        </button>
      </div>
      <nav class="nav">
        <div class="nav-cap">教学</div>
        <router-link to="/" class="nav-i">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3.5 10.5 12 3.5l8.5 7"/><path d="M5.5 9.6V20h13V9.6"/><path d="M9.8 20v-5.4h4.4V20"/></svg>
          <span>今日工作台</span>
        </router-link>
        <router-link to="/students" class="nav-i">
          <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="9" cy="8" r="3.1"/><path d="M3.4 19.6c.5-3 2.7-4.7 5.6-4.7s5.1 1.7 5.6 4.7"/><path d="M15.8 5.6a3.1 3.1 0 0 1 0 5"/><path d="M17.4 15c1.6.6 2.7 2 3 4.6"/></svg>
          <span>学生</span>
        </router-link>
        <router-link to="/schedule" class="nav-i">
          <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3.5" y="5" width="17" height="15.5" rx="2"/><path d="M3.5 10h17M8 3v4M16 3v4"/></svg>
          <span>课表与课时费</span>
        </router-link>

        <div class="nav-cap">题库与批改</div>
        <a href="/entry.html" class="nav-i">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 20h4.2L18.4 9.8l-4.2-4.2L4 15.8V20z"/><path d="M13.4 6.4l4.2 4.2"/></svg>
          <span>题库录题</span>
        </a>
        <a href="/batch.html" class="nav-i">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5 3.5 8 12 12.5 20.5 8 12 3.5z"/><path d="M3.5 12.6 12 17l8.5-4.4"/><path d="M3.5 16.7 12 21l8.5-4.3"/></svg>
          <span>批量入库</span>
        </a>
        <router-link to="/papers" class="nav-i">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 3.5h8l4.5 4.5v12.5H6z"/><path d="M14 3.5V8h4.5"/><path d="M9 12.5h6M9 16h6"/></svg>
          <span>出卷</span>
        </router-link>
        <!-- 批改工作台：零构建的独立页（与题库录题 / 批量入库同一层），
             自己做卷面分割与手写批改，不进 router 是为了随手甩给别人一个直链。 -->
        <!-- ?from=console：让工作台知道是「主控制台」进来的，返回回今日工作台
             （不传的话它会走缺省分支，把老师丢到学生页）。口径见 src/backTarget.js。 -->
        <a href="/workbench.html?from=console" class="nav-i">
          <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3.8" y="3.8" width="16.4" height="16.4" rx="2"/><path d="M7.6 12.2l3 3 5.6-6.4"/></svg>
          <span>批改工作台</span>
        </a>
        <router-link to="/notes" class="nav-i">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 5.4A2.4 2.4 0 0 1 7.4 3H19.5v15.6H7.4A2.4 2.4 0 0 0 5 21V5.4z"/><path d="M19.5 18.6H7.4"/></svg>
          <span>笔记</span>
        </router-link>
        <!-- 题库文件：正文放在磁盘上的那一份（Obsidian 可编辑），点进去能同步回库 -->
        <router-link to="/vault" class="nav-i">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7.2a2 2 0 0 1 2-2h4l2 2.2h8a2 2 0 0 1 2 2v8.4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>
          <span>题库文件</span>
        </router-link>

        <div class="nav-cap">系统</div>
        <router-link to="/settings" class="nav-i">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7.2h9.6M18.2 7.2H20M4 16.8h3.8M12.4 16.8H20"/><circle cx="16" cy="7.2" r="2.2"/><circle cx="10.2" cy="16.8" r="2.2"/></svg>
          <span>设置</span>
        </router-link>
      </nav>
      <div class="foot">
        <span class="foot-dot"></span>
        <span class="foot-txt">数据存在本机<br>共 {{ state.students.length }} 位学生</span>
      </div>
    </aside>

    <main class="content">
      <router-view />
    </main>

    <div class="toasts">
      <div v-for="t in toasts" :key="t.id" class="toast"
           :class="t.type === 'err' ? 'err' : (t.type === 'ok' ? 'ok' : '')">
        {{ t.message }}
      </div>
    </div>
  </div>`,
};
