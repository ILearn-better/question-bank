/**
 * 「排课时学生下拉框只显示在读学生」的检查。
 *
 *   node frontend/schedule_student_filter_check.js   # 退出码即结果（0 通过，非 0 失败）
 *
 * ## 测什么
 * 需求：添加排课时，已结课(ended) / 暂停(paused) 的学生不再出现在可选名单。
 * 两条断言线：
 *   1. 静态 —— 模板的 v-for 确实绑定了 selectableStudents，且它在 setup 的 return 里暴露了；
 *   2. 逻辑 —— 把源码里真实的 selectableStudents 函数体抠出来，喂不同状态的学生数据，
 *      验证「过滤掉结课/暂停」「保留在读和无 status 的老数据」「编辑历史课时保留当前学生」。
 *
 * 为什么抠源码而不是另写一份等价逻辑：另写的副本可能与源码漂移，测了个寂寞。
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const FRONTEND = path.dirname(fileURLToPath(import.meta.url));
const SRC = path.join(FRONTEND, 'src', 'views', 'Schedule.js');
const code = fs.readFileSync(SRC, 'utf8');

let failed = 0;
function check(name, cond, detail = '') {
  if (cond) {
    console.log('  [OK ] ' + name + (detail ? ': ' + detail : ''));
  } else {
    failed++;
    console.log('  [FAIL] ' + name + (detail ? ': ' + detail : ''));
  }
}

console.log('\n静态绑定');
check('模板里学生下拉框 v-for 用的是 selectableStudents',
  /<option v-for="s in selectableStudents"/.test(code));
check('setup 的 return 里暴露了 selectableStudents',
  /return\s*\{[\s\S]*?selectableStudents[\s\S]*?\};/.test(code));

// 从源码抠出 selectableStudents 的箭头函数体（非贪婪，到第一个 "\n    });"）
const m = code.match(/const selectableStudents = computed\(\(\) => \{([\s\S]*?)\n    \}\);/);
check('能从源码提取 selectableStudents 函数体', !!m);
if (!m) {
  console.log('\n提取失败，无法继续逻辑测试');
  process.exit(1);
}

// 用真实函数体构造可执行函数，注入 state / editing / form 三个自由变量
const fn = new Function('state', 'editing', 'form', m[1]);
const students = [
  { id: 1, name: '在读A', status: 'active' },
  { id: 2, name: '暂停B', status: 'paused' },
  { id: 3, name: '结课C', status: 'ended' },
  { id: 4, name: '老数据D' },              // 没有 status 字段 → 当在读
];
const names = (arr) => arr.map((s) => s.name).join('、');
// editing / form 在源码里是 Vue 的 ref/reactive：editing 用 .value，form 直接读属性
const run = (mode, studentId) => fn({ students }, { value: { mode } }, { student_id: studentId });

console.log('\n逻辑：新建排课');
const create = run('create', null);
check('结课/暂停被过滤', !create.some((s) => s.id === 2 || s.id === 3), names(create));
check('在读学生保留', create.some((s) => s.id === 1), names(create));
check('无 status 的老数据按在读保留', create.some((s) => s.id === 4), names(create));
check('正好 2 个可选', create.length === 2, create.length + ' 个');

console.log('\n逻辑：编辑历史课时');
const editEnded = run('edit', 3);
check('当前是结课学生时，额外保留它（下拉框不空白）',
  editEnded.some((s) => s.id === 3), names(editEnded));
check('其余结课/暂停仍被过滤',
  !editEnded.some((s) => s.id === 2), names(editEnded));
check('共 3 个（2 在读 + 当前结课生）', editEnded.length === 3, editEnded.length + ' 个');

const editActive = run('edit', 1);
check('当前是在读学生时不重复出现',
  editActive.filter((s) => s.id === 1).length === 1, names(editActive));
check('总数仍是 2 个', editActive.length === 2, editActive.length + ' 个');

console.log('\n逻辑：边界');
check('空学生列表返回空', fn({ students: [] }, { value: { mode: 'create' } }, {}).length === 0);
check('全是在读/无status时全保留',
  fn({ students: [students[0], students[3]] }, { value: { mode: 'create' } }, {}).length === 2);

console.log('\n' + (failed === 0 ? '全部通过 ✅' : failed + ' 项失败 ❌'));
process.exit(failed === 0 ? 0 : 1);
