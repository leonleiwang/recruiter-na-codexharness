export const WORKFLOW_ERROR = '处理招聘需求时出现问题，请稍后重试。';

const PRESENTATION_KINDS = new Set([
  'candidate_recommendation',
  'jd_confirmation',
  'requirement_collection',
  'recruitment_progress',
  'candidate_selection',
]);

function nonemptyText(value) {
  return typeof value === 'string' && value.trim() ? value : '';
}

export function composeWorkflowReply(result, resumeSubmission = null) {
  const primary = nonemptyText(result?.message);
  const fallback = result?.handled === true && result.message == null && !result.error
    ? '已处理。'
    : WORKFLOW_ERROR;
  const deliveryNotice = {
    accepted: '已提交钉钉文件投递。',
    unverified: '简历投递暂未得到确认，请稍后重试或联系 HR 安全获取。',
  }[resumeSubmission];
  const cardText = primary || fallback;
  const sessionText = nonemptyText(result?.plain_text) || cardText;
  const noticeSuffix = deliveryNotice ? ` ${deliveryNotice}` : '';
  return {
    cardText: cardText + noticeSuffix,
    sessionText: sessionText + noticeSuffix,
    followUp: nonemptyText(result?.follow_up_message),
  };
}

export function presentationDiagnostic(metadata) {
  if (!PRESENTATION_KINDS.has(metadata?.kind) || typeof metadata.version !== 'string'
    || !/^\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(metadata.version)) return '';
  return ` presentation_kind=${metadata.kind} presentation_version=${metadata.version}`;
}

export async function startWorkflowProgress(progress, logger = console) {
  try {
    return Boolean(await progress?.start?.({ stage: 'HIRING_WORKFLOW', text: '正在处理你的招聘需求…' }));
  } catch {
    logger.error('[reply] progress card startup failed');
    return false;
  }
}

function businessCode(receipt) {
  return receipt?.errcode ?? receipt?.errCode ?? receipt?.code;
}

function acceptedCode(code) {
  return code === 0 || (typeof code === 'string' && /^(?:0|ok)$/i.test(code));
}

async function sendSessionReply(responder, text) {
  const receipt = await responder.reply(text);
  const code = businessCode(receipt);
  return receipt?.success !== false && (code == null || acceptedCode(code));
}

async function submitResumeFile(delivery, responder, logger) {
  if (!nonemptyText(delivery.file_path) || !nonemptyText(delivery.filename)
    || typeof responder.sendFile !== 'function') return 'unverified';
  try {
    const receipt = await responder.sendFile({ filePath: delivery.file_path, filename: delivery.filename });
    if (receipt?.success !== false && acceptedCode(businessCode(receipt))) {
      return 'accepted';
    }
    logger.error('[resume-delivery] submission not acknowledged');
  } catch {
    // The provider exception can carry a local file path or a webhook token.
    logger.error('[resume-delivery] submission failed');
  }
  return 'unverified';
}

export async function deliverWorkflowReply(result, responder, cardStarted, logger = console) {
  const submission = result?.resume_delivery ? await submitResumeFile(result.resume_delivery, responder, logger) : null;
  const { cardText, sessionText, followUp } = composeWorkflowReply(result, submission);
  let finalized = false;
  if (cardStarted && responder.progress?.active && typeof responder.progress.finish === 'function') {
    try {
      finalized = Boolean(await responder.progress.finish(cardText));
    } catch {
      logger.error('[reply] progress card finalization failed');
    }
  }
  if (!finalized) {
    try {
      if (!await sendSessionReply(responder, sessionText)) throw new Error('Webhook rejected reply');
    } catch {
      logger.error('[reply] final session reply failed');
      return false;
    }
  }
  if (followUp) {
    try {
      if (!await sendSessionReply(responder, followUp)) throw new Error('Webhook rejected follow-up');
    } catch {
      logger.error('[reply] follow-up session reply failed');
    }
  }
  return true;
}
