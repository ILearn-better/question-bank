// 学生列表。核心是「一眼看到谁的反馈欠着」——待写反馈数直接列出来。
//
// 新增 / 编辑用的是共用的 StudentFormDialog（课表导入那边补学生档案也走同一份），
// 这样学生字段只有一处定义 —— 见 components/StudentFormDialog.js 的文件头。
//
// 2026-12-31 按「静室 · 排印优先」（B 方案）改：工具栏改名册的页眉（下划线筛选 + 搜索），
// 姓名加字标头像，空态分清「搜不到」与「这一档没人」并给出路。
import { computed, onMounted, ref } from 'vue';
import { studentsApi } from '../api.js';
import StudentFormDialog from '../components/StudentFormDialog.js';
import { fail, loadCurricula, loadStudents, money, ok, state } from '../store.js';

const STATUS_LABEL = { active: '在读', paused: '暂停', ended: '已结课', all: '全部' };

export default {
  name: 'Students',
  components: { StudentFormDialog },
  setup() {
    const rows = ref([]);
    const loading = ref(true);
    const filter = ref('active');
    const keyword = ref('');
    const editing = ref(null);        // { mode: 'create' | 'edit', student } | null

    async function load() {
      loading.value = true;
      try {
        rows.value = await studentsApi.list();
        await loadStudents(true);
      } catch (e) {
        fail(e.message);
      } finally {
        loading.value = false;
      }
    }

    const visible = computed(() => {
      const kw = keyword.value.trim().toLowerCase();
      return rows.value.filter((s) => {
        if (filter.value !== 'all' && s.status !== filter.value) return false;
        if (!kw) return true;
        return `${s.name} ${s.nickname || ''} ${s.grade || ''} ${s.school || ''}`.toLowerCase().includes(kw);
      });
    });

    // 各档人数：直接由 rows 数出来（rows 本来就是全量，visible 才是过滤后的）
    const counts = computed(() => ({
      active: rows.value.filter((s) => s.status === 'active').length,
      paused: rows.value.filter((s) => s.status === 'paused').length,
      ended: rows.value.filter((s) => s.status === 'ended').length,
      all: rows.value.length,
    }));
    const searching = computed(() => keyword.value.trim().length > 0);

    function openCreate() {
      editing.value = { mode: 'create', student: null };
    }

    function openEdit(s) {
      editing.value = { mode: 'edit', student: s };
    }

    async function onSaved() {
      editing.value = null;
      await load();
    }

    async function remove(s) {
      if (!confirm(`确认删除「${s.name}」？该学生的课时与反馈记录会一并删除，且不可恢复。`)) return;
      try {
        await studentsApi.remove(s.id);
        ok('已删除');
        await load();
      } catch (e) {
        fail(e.message);
      }
    }

    // 字标头像：只是视觉锚点（取姓的第一个字），不做任何排序 / 分组依据
    function avaTier(s) {
      const c = String(s.name || 'S').charCodeAt(0) || 0;
      return (c % 4) + 1;
    }

    onMounted(async () => {
      await loadCurricula();
      await load();
    });

    return {
      rows, visible, loading, filter, keyword, editing, state,
      counts, searching, statusLabel: STATUS_LABEL, avaTier,
      openCreate, openEdit, onSaved, remove, money,
    };
  },
  template: `
  <div>
    <div class="page-head">
      <h1>学生</h1>
      <span class="sub">在读 {{ counts.active }} · 暂停 {{ counts.paused }} · 已结课 {{ counts.ended }}</span>
      <div class="spacer"></div>
      <button class="btn primary" @click="openCreate">＋ 添加学生</button>
    </div>

    <div class="toolbar">
      <div class="chips">
        <span class="chip" :class="{on: filter==='active'}" @click="filter='active'">在读<i>{{ counts.active }}</i></span>
        <span class="chip" :class="{on: filter==='paused'}" @click="filter='paused'">暂停<i>{{ counts.paused }}</i></span>
        <span class="chip" :class="{on: filter==='ended'}" @click="filter='ended'">已结课<i>{{ counts.ended }}</i></span>
        <span class="chip" :class="{on: filter==='all'}" @click="filter='all'">全部<i>{{ counts.all }}</i></span>
      </div>
      <div class="search">
        <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="6.5"/><path d="m20 20-4.2-4.2"/></svg>
        <input type="text" v-model="keyword" placeholder="搜索姓名 / 年级 / 学校" aria-label="搜索学生">
      </div>
    </div>

    <div v-if="loading" class="empty">加载中…</div>
    <div v-else-if="!visible.length" class="empty-state">
      <div class="es-ic">
        <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="6.5"/><path d="m20 20-4.2-4.2"/></svg>
      </div>
      <template v-if="searching">
        <b>没有找到「{{ keyword.trim() }}」</b>
        <p>换个名字、年级或学校试试；也可以清空搜索回到全部学生。</p>
        <div class="es-act">
          <button class="btn sm" @click="keyword = ''">清空搜索</button>
          <button class="btn sm ghost" @click="filter = 'all'">查看全部学生</button>
          <button class="btn sm ghost" @click="openCreate">＋ 添加学生</button>
        </div>
      </template>
      <template v-else-if="rows.length">
        <b>还没有「{{ statusLabel[filter] }}」的学生</b>
        <p>这一档暂时没人；换一档看看，或者直接添加一个。</p>
        <div class="es-act">
          <button class="btn sm" @click="filter = 'all'">查看全部（{{ rows.length }}）</button>
          <button class="btn sm ghost" @click="openCreate">＋ 添加学生</button>
        </div>
      </template>
      <template v-else>
        <b>还没有学生</b>
        <p>先加一个学生，才能给他排课、交作业和写反馈。</p>
        <div class="es-act">
          <button class="btn sm primary" @click="openCreate">＋ 添加学生</button>
        </div>
      </template>
    </div>

    <table v-else class="tbl stu-tbl">
      <thead>
        <tr>
          <th>姓名</th><th>年级 / 体系</th><th>单价</th>
          <th>已上</th><th>最近上课</th><th>待写反馈</th><th></th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="s in visible" :key="s.id">
          <td>
            <div class="stu-cell">
              <span class="ava" :class="'t' + avaTier(s)">{{ s.name.slice(0, 1) }}</span>
              <div style="min-width:0">
                <router-link :to="'/students/' + s.id" class="stu-name">{{ s.name }}</router-link>
                <div class="cell-sub" v-if="s.nickname">{{ s.nickname }}</div>
              </div>
            </div>
          </td>
          <td>
            <div>{{ s.grade || '—' }}</div>
            <div class="cell-sub">{{ (s.curriculum_names || []).join(' / ') || '未设体系' }}</div>
          </td>
          <td>
            <span v-if="s.hourly_rate">{{ money(s.hourly_rate) }}<span class="small muted">/{{ s.rate_unit === 'session' ? '次' : '小时' }}</span></span>
            <span v-else class="muted">未设 · 未计费</span>
          </td>
          <td class="num-cell">
            {{ s.stats.lesson_done }} 节
            <div class="cell-sub">{{ (s.stats.minutes_total / 60).toFixed(1) }} 小时</div>
          </td>
          <td class="small">{{ s.stats.last_lesson_at ? s.stats.last_lesson_at.slice(0, 10) : '—' }}</td>
          <td>
            <span v-if="s.stats.feedback_pending" class="tag orange">{{ s.stats.feedback_pending }} 节</span>
            <span v-else class="tag green">已清</span>
          </td>
          <td class="row-acts">
            <button class="btn ghost sm" @click="openEdit(s)">编辑</button>
            <button class="btn ghost sm danger" @click="remove(s)">删除</button>
          </td>
        </tr>
      </tbody>
    </table>

    <StudentFormDialog v-if="editing" :student="editing.student"
                       @close="editing = null" @saved="onSaved" />
  </div>`,
};
