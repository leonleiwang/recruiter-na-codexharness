/** Recruiter-Na v5 hiring-manager routing. */

const QUICK_START_GUIDE = [
  '### 👋 招聘娜快速上手指引',
  '- 🎯 **已有标准岗位筛选**：`我想招一个 HRSSC` / `直接筛学科运营`',
  '- 👀 **先看简历找灵感**：`先帮我看看 XX 岗位的简历怎么样`',
  '- 📝 **按新 JD 生成标准**：直接把 JD 发给我，自动生成临时标准并支持一句话微调',
  '- 📄 **正式岗位 Policy 注册**：直接发送 JD 文件/图片（DOCX/PDF/TXT）或说「注册 XX 岗位 Policy」，自动生成并同步到钉钉多维表「岗位Policy表」轻审批/抽检',
  '- 🔍 **候选人对比与未通过复核**：`第1和第2个有什么区别` / `未通过的人为什么没过`',
  '- 🗂️ **进度与工单管理**：`查看我的招聘进展` / `换一批` / `选第1个` / `取消当前工单`',
].join('\n');

export async function handleControlCommand(envelope, responder = {}) {
  const text = String(envelope?.text || '').trim();
  if (text === '/help' || text === '帮助') {
    console.log(`[router] /help msg=${envelope.messageId}`);
    await responder.reply?.(QUICK_START_GUIDE);
    console.log(`[reply] source=router msg=${envelope.messageId}`);
    return true;
  }
  if (text !== '/new') return false;
  console.log(`[router] /new msg=${envelope.messageId}`);
  await responder.reply?.('请直接发送“我要招一个……”创建新招聘需求；已有需求不会因 /new 被清空。');
  console.log(`[reply] source=router msg=${envelope.messageId}`);
  return true;
}

/**
 * v5 deliberately sends every ordinary hiring-manager message through the
 * owner-scoped workflow. Public profile/JD/resume browsing routes were removed.
 */
export function shouldUseHiringWorkflow(text) {
  return Boolean(String(text || '').trim());
}
