
'use strict';
/* schema v2 数据契约：校验、导入导出、编辑器转换。
 * 浏览器与 Node 通用（无 DOM 依赖），tests/test-core.mjs 直接 import 本模块。 */
export const PensieveData = (() => {
  const workflows = {morning_plan:'下一件事', conflict:'任务冲突', rest_vs_work:'工作与休息'};
  const sources = {real:'即时记录', reconstructed:'历史还原', synthetic:'合成场景', demo:'演示题'};
  // 时区约定统一收敛：shanghaiTime 的 Intl 时区与时间戳的偏移量后缀三处共用
  const ZONE = 'Asia/Shanghai';
  const ZONE_OFFSET = '+08:00';
  const clone = value => JSON.parse(JSON.stringify(value));
  const assert = (ok, message) => { if (!ok) throw new Error(message); };
  const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
  // 键序无关的结构化相等：JSON.stringify 对键序敏感，重序列化的备份会被误判为不同
  const canonical = value => Array.isArray(value) ? value.map(canonical)
    : object(value) ? Object.fromEntries(Object.keys(value).sort().map(k => [k, canonical(value[k])]))
    : value;
  const same = (a, b) => JSON.stringify(canonical(a)) === JSON.stringify(canonical(b));
  const text = value => typeof value === 'string' && value.trim().length > 0;
  const needsAnswer = record => !record.row.reviewed && !record.skipped;
  function validTime(value) {
    const m=/^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$/.exec(value);
    return !!m && Number(m[1].slice(0,4))>0 && Number(m[2])<24 && Number(m[3])<60 && Number(m[4]||0)<60 && Number.isFinite(Date.parse(value)) && new Date(m[1]).toISOString().slice(0,10)===m[1];
  }
  function keys(q) {
    assert(object(q) && text(q.instructions), '问题需要清晰的描述');
    assert(Object.keys(q).every(k => ['type','instructions','criteria'].includes(k)), '问题包含当前训练格式不支持的字段');
    if (q.type === 'choice') {
      assert(object(q.criteria) && Object.keys(q.criteria).length >= 2, '选择题至少需要两个行动');
      assert(Object.entries(q.criteria).every(([k,v]) => text(k) && text(v)), '选项名称与描述不能为空');
      return Object.keys(q.criteria);
    }
    if (q.type === 'score') {
      assert(Array.isArray(q.criteria) && q.criteria.length >= 2 && q.criteria.every(text), '评分题至少需要两个有描述的档位');
      return q.criteria.map((_,i) => String(i));
    }
    assert(q.type === 'noul', '仅支持 choice、score、noul 三种题型');
    if (q.criteria !== undefined && q.criteria !== null) {
      assert(object(q.criteria) && Object.keys(q.criteria).sort().join(',') === 'false,true' && Object.values(q.criteria).every(text), '是非题选项必须是 false / true');
    }
    return ['false','true'];
  }
  function answer(q, key) {
    assert(keys(q).includes(key), '答案不在选项中');
    return q.type === 'score' ? Number(key) : q.type === 'noul' ? key === 'true' : key;
  }
  function gold(q, key) {
    return {answer:answer(q,key), probabilities:Object.fromEntries(keys(q).map(k=>[k, k===key?1:0]))};
  }
  function validate(row, allowUnanswered=false) {
    assert(object(row) && row.schema_version === 2, '需要 schema_version 为 2 的场景');
    for (const k of ['id','group_id','observed_at','label_version','workflow']) assert(text(row[k]), `缺少 ${k}`);
    assert(Object.hasOwn(workflows,row.workflow), '场景类型应为下一件事、任务冲突或工作与休息');
    assert(Object.hasOwn(sources,row.source), '来源必须是 real / reconstructed / synthetic / demo');
    assert(typeof row.reviewed === 'boolean', 'reviewed 必须是布尔值');
    assert(validTime(row.observed_at), '原始决策时间需要是有效日期并包含时区');
    assert(object(row.state) && Object.keys(row.state).length>0, '场景信息不能为空');
    assert(object(row.questions) && Object.keys(row.questions).length>0, '至少需要一个问题');
    assert(object(row.gold), 'gold 必须是对象；未作答请填写空对象 {}');
    assert(Object.keys(row.gold).every(qid=>Object.hasOwn(row.questions,qid)), '答案中包含未知的问题');
    for (const [qid,q] of Object.entries(row.questions)) {
      assert(text(qid), '问题标识不能为空');
      const optionKeys = keys(q);
      if (!Object.hasOwn(row.gold,qid)) {
        assert(allowUnanswered && !row.reviewed, '已确认场景必须回答全部问题');
        continue;
      }
      const g = row.gold[qid];
      assert(object(g) && object(g.probabilities), `${qid} 的答案格式不正确`);
      assert(Object.keys(g.probabilities).length === optionKeys.length && optionKeys.every(k=>Object.hasOwn(g.probabilities,k)), `${qid} 的概率键不匹配`);
      const probabilities = optionKeys.map(k=>g.probabilities[k]);
      assert(probabilities.every(p=>typeof p==='number' && Number.isFinite(p) && p>=0 && p<=1), '概率需要是 0 到 1 的有限数值');
      assert(Math.abs(probabilities.reduce((a,b)=>a+b,0)-1)<=1e-6, '概率总和必须为 1');
      // 并列最高（如标注者不确定的 0.5/0.5）任选其一都合法，不能只认第一个
      const max = Math.max(...probabilities);
      assert(probabilities.some((p,i)=>p===max && g.answer===answer(q,optionKeys[i])), '答案与最高概率选项不一致');
    }
    return row;
  }
  function validateMany(rows,allowUnanswered=false) {
    assert(Array.isArray(rows) && rows.length>0, '文件中没有场景');
    const ids=new Set();
    for (const row of rows) { validate(row,allowUnanswered); assert(!ids.has(row.id),`文件内重复的场景标识：${row.id}`); ids.add(row.id); }
    return rows;
  }
  function parseImport(content) {
    const input=content.replace(/^\uFEFF/,'').trim();
    assert(input, '导入文件为空');
    let parsed;
    try { parsed=JSON.parse(input); }
    catch { parsed=input.split(/\r?\n/).filter(s=>s.trim()).map((line,i)=>{try{return JSON.parse(line);}catch{throw new Error(`第 ${i+1} 行不是有效的 JSON`);}}); }
    if (object(parsed) && parsed.format === 'pensieve-backup') {
      assert(parsed.version === 1 && Array.isArray(parsed.records), '不支持的备份版本');
      // 先校验记录形状再解构 row：null/原始类型应报“无效备份记录”而非裸 TypeError
      for (const record of parsed.records) assert(object(record) && object(record.row), '无效备份记录');
      const rows=parsed.records.map(record=>record.row);
      if(rows.length) validateMany(rows,true);
      for (const record of parsed.records) {
        assert(record.skipped===undefined || (typeof record.skipped==='boolean' && !(record.skipped && record.row.reviewed)), '跳过状态无效');
        if(record.editor !== undefined) validateEditor(record.editor,false);
        if(record.pending !== undefined) {
          assert(object(record.pending) && object(record.pending.selections) && typeof record.pending.reason==='string', '无效的答题草稿');
          for(const [qid,key] of Object.entries(record.pending.selections)) assert(Object.hasOwn(record.row.questions,qid) && keys(record.row.questions[qid]).includes(key),'草稿答案不在选项中');
        }
      }
      if(parsed.editorDraft) validateEditor(parsed.editorDraft,false);
      return {records:clone(parsed.records), editorDraft:parsed.editorDraft ? clone(parsed.editorDraft):null};
    }
    const rows=Array.isArray(parsed)?parsed:[parsed];
    validateMany(rows,true);
    return {records:rows.map(row=>({row:clone(row)})),editorDraft:null};
  }
  function merge(records,incoming) {
    const result=clone(records), known=new Map(result.map(r=>[r.row.id,r]));
    let added=0,skipped=0;
    for (const item of incoming) {
      const current=known.get(item.row.id);
      if(current) {
        // 键序无关比较，且覆盖全部可选字段——此前只比 row/pending，
        // editor/skipped/annotation/feedback 的差异会被静默丢弃
        const identical=['row','pending','editor','skipped','annotation','feedback'].every(f=>same(current[f] ?? null, item[f] ?? null));
        assert(identical,`场景 ${item.row.id} 已存在但内容不同。为避免覆盖，整批导入已取消。`);
        skipped++;
      }
      else {const copy=clone(item);result.push(copy);known.set(copy.row.id,copy);added++;}
    }
    return {records:result,added,skipped};
  }
  function exportRows(records,version) {
    const rows=records.map(r=>r.row).filter(r=>r.reviewed && r.source!=='demo' && r.label_version===version);
    // 空集导出是正常情况：跳过校验，避免误报“文件中没有场景”
    if(rows.length) validateMany(rows);
    return rows;
  }
  function uuid(){return globalThis.crypto?.randomUUID?.() || `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;}
  function shanghaiTime(date=new Date()) {
    const p=Object.fromEntries(new Intl.DateTimeFormat('en-CA',{timeZone:ZONE,year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).formatToParts(date).map(p=>[p.type,p.value]));
    return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}`;
  }
  function newEditor() {
    return {id:`case-${uuid()}`,group_id:`event-${uuid()}`,datetime:shanghaiTime(),workflow:'morning_plan',source:'real',label_version:'v1',available:'',energy:'',goal:'',constraints:'',context:'',tasks:[{key:'A',action:'',duration:'',deadline:'',delay:''},{key:'B',action:'',duration:'',deadline:'',delay:''}]};
  }
  function validateEditor(e,complete=true) {
    assert(object(e), '场景草稿格式无效');
    for(const key of ['id','group_id','datetime','workflow','source','label_version','available','energy','goal','constraints','context']) assert(typeof e[key]==='string',`场景草稿缺少 ${key}`);
    assert(Object.hasOwn(workflows,e.workflow)&&['real','reconstructed','synthetic'].includes(e.source),'草稿类型或来源无效');
    assert(Array.isArray(e.tasks)&&e.tasks.length>=2&&e.tasks.length<=8,'需要 2–8 个候选行动');
    assert(new Set(e.tasks.map(t=>t.key)).size===e.tasks.length,'候选行动标识重复');
    for(const t of e.tasks) {assert(object(t)&&['key','action','duration','deadline','delay'].every(k=>typeof t[k]==='string'),'候选行动字段无效');assert(/^[A-H]$/.test(t.key),'行动标识需要是 A–H');}
    if(!complete)return e;
    assert(text(e.group_id)&&text(e.label_version),'事件分组和标注版本不能为空');
    assert(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(e.datetime)&&validTime(e.datetime+':00'+ZONE_OFFSET),'请填写有效的决策时间');
    assert(e.available!==''&&Number.isInteger(Number(e.available))&&Number(e.available)>=0,'请填写有效的可用分钟数');
    assert(text(e.energy)&&text(e.goal),'请填写当时精力和当前目标');
    for(const t of e.tasks){assert(text(t.action),'请填写每个候选行动');assert(t.duration===''||(Number.isInteger(Number(t.duration))&&Number(t.duration)>=0),'行动耗时应为非负整数或留空');}
    return e;
  }
  function fromEditor(e,original) {
    validateEditor(e);
    const stamp=e.datetime+':00'+ZONE_OFFSET;
    const row={schema_version:2,id:e.id,group_id:e.group_id.trim(),observed_at:stamp,source:e.source,reviewed:false,label_version:e.label_version.trim(),workflow:e.workflow,
      state:{datetime:stamp,available_minutes:Number(e.available),energy:e.energy.trim(),current_goal:e.goal.trim(),constraints:e.constraints.split('\n').map(s=>s.trim()).filter(Boolean),tasks:e.tasks.map(t=>({id:t.key,action:t.action.trim(),duration_minutes:t.duration===''?null:Number(t.duration),deadline:t.deadline.trim()||null,delay_cost:t.delay.trim()||'未知'}))},
      questions:{next_action:{type:'choice',instructions:'结合当前目标和约束，选择我认可的下一步行动。',criteria:Object.fromEntries(e.tasks.map(t=>[t.key,t.action.trim()]))}},gold:{}};
    if(e.context.trim())row.state.context=e.context.trim();
    if(original?.annotation)row.annotation=clone(original.annotation);
    if(original?.feedback)row.feedback=clone(original.feedback);
    return validate(row,true);
  }
  return {workflows,sources,clone,assert,keys,gold,validate,validateMany,parseImport,merge,exportRows,newEditor,validateEditor,fromEditor,shanghaiTime,needsAnswer};
})();

