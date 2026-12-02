const hostLabel = document.querySelector("#host");
const connectButton = document.querySelector("#connect");
const exportButton = document.querySelector("#export");
const status = document.querySelector("#status");
const pairingLink = document.querySelector("#pairing-link");
const destination = document.querySelector("#destination");
let destinationUrl = null;
let pairingCode = "";
let connectInProgress = false;
let activePage = null;
let selectedRequest = null;
let requests = [];
let boundOrigin = '';
let isAssistant = false;
let reviewedAccount = null;
const bindButton = document.querySelector('#bind-assistant');
const forgetButton = document.querySelector('#forget-assistant');
const refreshButton = document.querySelector('#refresh-requests');
const requestChoice = document.querySelector('#request-choice');
const requestSummary = document.querySelector('#request-summary');

function setStatus(message, isError = false) {
  status.textContent = message;
  status.dataset.state = isError ? "error" : "ok";
}

async function currentTab() {
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (!tab?.id || !tab.url) throw new Error("请先打开已登录的网站页面。");
  const url = new URL(tab.url);
  SigninConnector.assistantOrigin(url.href);
  return { tab, url };
}

async function loadPage() {
  try {
    const { tab, url } = await currentTab();
    activePage = {tab, url};
    hostLabel.textContent = url.hostname;
    const page = await SigninConnector.readAssistant(tab, chrome, url.origin).catch(() => null);
    isAssistant = page?.assistant === true && page.origin === url.origin;
    bindButton.hidden = !isAssistant;
    bindButton.disabled = false;
    exportButton.disabled = isAssistant || url.protocol !== 'https:';
    const saved = await chrome.storage?.local?.get('assistantOrigin');
    boundOrigin = saved?.assistantOrigin ? SigninConnector.assistantOrigin(saved.assistantOrigin) : '';
    document.querySelector('#bound-assistant').textContent = boundOrigin
      ? '已绑定助手：' + boundOrigin : '首次请在自己的助手页面打开扩展，点击“绑定当前助手”。';
    forgetButton.hidden = !boundOrigin;
    document.querySelector('#manual-pairing').open = !boundOrigin;
    forgetButton.disabled = false;
    refreshButton.hidden = !boundOrigin || isAssistant;
    refreshButton.disabled = false;
    updatePairingLink();
    if (isAssistant) {
      setStatus('当前助手：' + url.origin + '。确认这是自己的助手后绑定；然后在本页发起连接，切到目标网站打开扩展。');
    } else if (boundOrigin) await refreshRequests();
  } catch (error) {
    activePage = null;
    hostLabel.textContent = "请先打开已登录的网站";
    setStatus(error.message, true);
  }
}

function updatePairingLink() {
  if (connectInProgress) return;
  selectedRequest = null;
  reviewedAccount = null;
  requestSummary.hidden = true;
  destinationUrl = null;
  pairingCode = "";
  destination.hidden = true;
  connectButton.disabled = true;
  connectButton.textContent = "识别网页并连接账号";
  try {
    const link = new URL(pairingLink.value.trim());
    const fragment = new URLSearchParams(link.hash.slice(1));
    const code = fragment.get("signin-pairing") || "";
    const loopbackAssistant = link.protocol === "http:"
      && ["localhost", "127.0.0.1"].includes(link.hostname);
    if ((link.protocol !== "https:" && !loopbackAssistant) || link.username || link.password
        || link.pathname !== "/" || link.search || !/^[A-Za-z0-9_-]{8,32}\.[A-Za-z0-9_-]{20,64}$/.test(code)) {
      throw new Error("请粘贴签到助手生成的 HTTPS 链接；HTTP 仅支持本机 localhost 或 127.0.0.1。");
    }
    destinationUrl = new URL("/api/browser-session-pairings/complete", link.origin);
    pairingCode = code;
    destination.textContent = "登录会话将发送到：" + link.origin + "。请确认这是你自己的签到助手地址。";
    destination.hidden = false;
    connectButton.disabled = !activePage || isAssistant || activePage.url.protocol !== 'https:';
  } catch (error) {
    destination.textContent = error instanceof TypeError
      ? "链接无效。请粘贴签到助手生成的完整连接链接。" : error.message;
    destination.hidden = !pairingLink.value.trim();
  }
}

function useRequest(request) {
  if (connectInProgress) return;
  if (!request) {
    pairingLink.value = '';
    updatePairingLink();
    return;
  }
  pairingLink.value = request.assistant_origin + '/#signin-pairing=' + encodeURIComponent(request.code);
  updatePairingLink();
  selectedRequest = request;
  requestSummary.hidden = false;
  requestSummary.textContent = (request.mode === 'repair' ? '修复原任务：' : request.task_id ? '连接原任务：' : '连接请求：')
    + (request.task_name || (request.mode === 'discovery' ? '自动添加当前网站' : request.target_origin))
    + (request.task_id ? '（任务 ' + request.task_id + '）\n原账号：'
      + (request.expected_account?.label || '无法自动识别，需人工核对') : '');
  connectButton.textContent = request.task_id ? '核对当前账号' : '识别网页并连接账号';
}

async function refreshRequests() {
  if (connectInProgress || !activePage || !boundOrigin) return;
  refreshButton.disabled = true;
  try {
    requests = await SigninConnector.pendingRequests(boundOrigin, activePage.url.origin);
    const choices = document.querySelector('#request-choices');
    choices.hidden = requests.length < 2;
    requestChoice.replaceChildren();
    const addOption = (label, value) => {
      const option = document.createElement('option');
      option.textContent = label;
      option.value = value;
      requestChoice.append(option);
    };
    if (requests.length > 1) {
      addOption('请选择本次要连接的任务', '');
      for (const request of requests) addOption((request.task_name || (request.mode === 'discovery' ? '自动添加网站' : '连接网站表单'))
        + (request.task_id ? ' · 任务 ' + request.task_id : ''), request.id);
      useRequest(null);
      setStatus('有多个连接请求，请先选择任务，避免连接到错误账号。');
    } else if (requests.length === 1) {
      useRequest(requests[0]);
      setStatus('已收到助手请求。核对任务和地址后点击连接；不会自动读取登录会话。');
    } else {
      useRequest(null);
      setStatus('没有此网站的有效连接请求。请保留已登录的助手标签页，在助手发起连接后再点“读取助手连接请求”；也可使用备用链接。');
    }
  } catch {
    setStatus('无法读取助手请求。请打开已绑定的助手并登录，或改用备用链接。', true);
  } finally { refreshButton.disabled = false; }
}

async function bindAssistant() {
  if (!activePage || !isAssistant) return;
  const {tab, url} = activePage;
  bindButton.disabled = true;
  try {
    // Request permission before awaiting anything else, preserving the click gesture.
    const granted = await chrome.permissions.request({origins: [SigninConnector.permissionPattern(url.href)]});
    if (!granted) throw new Error('需要允许访问你确认的助手地址。');
    const page = await SigninConnector.readAssistant(tab, chrome, url.origin);
    if (!page?.assistant || page.origin !== url.origin) throw new Error('助手页面已切换，请重新打开扩展。');
    await chrome.storage.local.set({assistantOrigin: url.origin});
    await loadPage();
    setStatus('已绑定 ' + url.origin + '。回助手发起连接，切到目标网站打开扩展即可。');
  } catch (error) { setStatus(error.message || '绑定失败，请重试。', true); }
  finally { bindButton.disabled = false; }
}

async function browserAccount(tab, origin) {
  const items = await chrome.scripting.executeScript({target: {tabId: tab.id}, func: () => {
    let id = null;
    try {
      const raw = localStorage.getItem('auth_user') || '';
      const user = raw.length <= 32768 ? JSON.parse(raw) : null;
      if (Number.isSafeInteger(user?.id) && user.id > 0) id = String(user.id);
    } catch {}
    return {origin: location.origin, accountId: id};
  }});
  const result = items[0]?.result;
  if (!result || result.origin !== origin) throw new Error('网页已切换，请重新打开扩展。');
  return result.accountId;
}

function pageHints(tab) {
  return chrome.scripting.executeScript({
    target: { tabId: tab.id },
    func: () => {
      const visible = (element) => {
        const rect = element.getBoundingClientRect();
        const style = getComputedStyle(element);
        return rect.width > 0 && rect.height > 0 && style.visibility !== "hidden"
          && style.display !== "none" && style.opacity !== "0"
          && !element.closest('[aria-hidden="true"]');
      };
      const alreadyDonePattern = /(今日|今天).{0,12}(?:已经|已)(?:完成)?(?:签到|打卡)|(?:已经|已)(?:签到|打卡)|already.{0,20}(?:checked|signed|claim)|(?:checked|signed)\s+in.{0,16}already/i;
      const successPattern = /(?:签到|打卡|领取).{0,8}(?:成功|完成)|(?:成功|完成).{0,8}(?:签到|打卡|领取)|check[\s-]?in.{0,12}(?:success|complete)|(?:success|complete).{0,12}check[\s-]?in|claim.{0,12}(?:success|complete)/i;
      const documents = [document];
      const seen = new Set(documents);
      let scannedFrames = 0;
      for (let i = 0; i < documents.length; i += 1) {
        for (const frame of documents[i].querySelectorAll('iframe,frame')) {
          if (++scannedFrames > 100) break;
          if (!visible(frame)) continue;
          // Only inspect accessible same-origin documents. Never follow frame
          // URLs or collect their query strings, which can contain login tokens.
          try {
            const child = frame.contentDocument;
            if (child && !seen.has(child)) {
              documents.push(child);
              seen.add(child);
            }
          } catch {}
        }
        if (scannedFrames > 100) break;
      }
      const buttonTexts = documents.flatMap(doc => [...doc.querySelectorAll("button,[role=button],input[type=button],input[type=submit]")])
        .filter(visible)
        .map((element) => (element.innerText || element.value || element.getAttribute("aria-label") || "").trim())
        .filter((text) => text.length <= 80 && /(签到|打卡|check\s?-?in|daily|claim|领取)/i.test(text)
          && !/(记录|规则|说明|攻略|教程|帮助|查看)/.test(text)
          && !alreadyDonePattern.test(text) && !successPattern.test(text))
        .sort((left, right) => {
          const score = (text) => /(签到|打卡|check\s?-?in)/i.test(text) ? 3 : /daily/i.test(text) ? 2 : 1;
          return score(right) - score(left);
        })
        .slice(0, 20);
      const successTexts = [];
      const alreadyDoneTexts = [];
      documents.flatMap(doc => (doc.body?.innerText || "").split(/\n+/))
        .map((text) => text.trim())
        .filter((text) => text.length > 0 && text.length <= 160)
        .forEach((text) => {
          if (alreadyDonePattern.test(text)) alreadyDoneTexts.push(text);
          else if (successPattern.test(text)) successTexts.push(text);
        });
      const resourceHosts = [...new Set(documents.flatMap(doc => {
        try { return [...doc.defaultView.performance.getEntriesByType("resource")].slice(-200); } catch { return []; }
      })
        .map((entry) => {
          try { return new URL(entry.name).hostname; } catch { return ""; }
        })
        .filter(Boolean))].slice(0, 100);
      return {
        pageTitle: document.title || "",
        buttonTexts: [...new Set(buttonTexts)].slice(0, 20),
        successTexts: [...new Set(successTexts)].slice(0, 20),
        alreadyDoneTexts: [...new Set(alreadyDoneTexts)].slice(0, 20),
        resourceHosts,
      };
    },
  }).then((items) => items[0]?.result || {buttonTexts: [], successTexts: [], alreadyDoneTexts: []});
}

async function connectSession() {
  if (connectInProgress) return;
  connectInProgress = true;
  connectButton.disabled = true;
  pairingLink.disabled = true;
  try {
    if (!destinationUrl || !pairingCode) throw new Error("请先粘贴有效的一次性连接链接。");
    if (!activePage) throw new Error("请在已登录的目标网站标签页重新打开扩展。");
    const {tab, url} = activePage;
    const service = new URL(pairingLink.value.trim());
    if (url.origin === service.origin) throw new Error("当前打开的是签到助手。请切回已登录的目标网站标签页，再打开扩展连接。");
    if (url.protocol !== 'https:') throw new Error('目标网站必须使用 HTTPS。');
    if (selectedRequest && selectedRequest.expires_at <= Date.now()) throw new Error('连接请求已过期，请回助手重新发起。');
    const granted = await chrome.permissions.request({
      permissions: ["cookies"],
      origins: [SigninConnector.permissionPattern(url.href), SigninConnector.permissionPattern(service.href)],
    });
    if (!granted) throw new Error("需要允许读取当前网站会话并连接你指定的签到助手。");
    const current = await currentTab();
    if (current.tab.id !== tab.id || current.url.href !== url.href) {
      throw new Error("网页已切换，请在目标网站签到页重新打开扩展后连接。");
    }
    if (selectedRequest) {
      if (!await SigninConnector.stillPending(selectedRequest)) throw new Error('助手请求已更改、使用或失效，请返回助手重新发起。');
      if (selectedRequest.task_id) {
        const id = await browserAccount(tab, url.origin);
        const expected = selectedRequest.expected_account?.id;
        if (id && expected && id !== expected) {
          reviewedAccount = null;
          throw new Error('当前浏览器为账号 ID ' + id + '，原任务为账号 ID ' + expected + '。请切回原账号，或另建任务；原任务未更改。');
        }
        if (!reviewedAccount || reviewedAccount.code !== pairingCode || reviewedAccount.id !== id) {
          reviewedAccount = {code: pairingCode, id};
          requestSummary.hidden = false;
          requestSummary.textContent += '\n当前浏览器：' + (id ? '账号 ID ' + id + '（浏览器提示）' : '无法读取账号 ID');
          connectButton.textContent = selectedRequest.mode === 'repair' ? '确认原账号，修复并验证' : '确认账号并连接';
          setStatus(selectedRequest.mode === 'repair'
            ? '请核对上方账号。再次点击后发送登录状态；支持的网站由官网核对原账号，成功后会执行一次真实签到验证。无法核对的网站需回助手人工确认。'
            : '请核对上方账号，再次点击后才会读取并发送登录状态。');
          return;
        }
      }
    }

    setStatus("正在识别当前网页并读取登录状态…");
    const [pageData, cookies, hints] = await Promise.all([
      chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: () => ({
          origin: location.origin,
          localStorage: Object.keys(localStorage).map((name) => ({name, value: localStorage.getItem(name)})),
          sessionStorageCount: sessionStorage.length,
        }),
      }).then((items) => items[0]?.result),
      chrome.cookies.getAll({url: tab.url}),
      pageHints(tab),
    ]);
    if (!pageData || pageData.origin !== url.origin) throw new Error("网页已切换或无法读取，请在目标网站签到页重新打开扩展后连接。");
    if (cookies.length > 500 || pageData.localStorage.length > 500) throw new Error("此网站的登录数据过多，暂不支持自动连接。");
    if (!cookies.length && !pageData.localStorage.length) {
      const reason = pageData.sessionStorageCount
        ? "此网站将登录状态保存在 sessionStorage，当前扩展无法安全导入。"
        : "当前页面没有可用的登录状态，请先登录网站后重试。";
      throw new Error(reason);
    }
    const state = {
      cookies: cookies.map(playwrightCookie),
      origins: [{origin: pageData.origin, localStorage: pageData.localStorage}],
    };
    const size = new TextEncoder().encode(JSON.stringify(state)).length;
    if (size > 512 * 1024) throw new Error("登录状态超过 512 KiB，请清理网站存储后重试。");
    const beforeSend = await currentTab();
    if (beforeSend.tab.id !== tab.id || beforeSend.url.href !== url.href) throw new Error('网页已切换，未发送登录状态。请重新打开扩展。');
    if (selectedRequest && !await SigninConnector.stillPending(selectedRequest)) throw new Error('助手请求已失效，未发送登录状态。');

    setStatus((service.protocol === "https:" ? "正在通过 HTTPS 发送登录状态到 " : "正在通过本机连接发送登录状态到 ")
      + service.hostname + "…");
    const response = await fetch(destinationUrl.href, {
      method: "POST",
      headers: {"Content-Type": "application/json", Accept: "application/json"},
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(90000),
      body: JSON.stringify({code: pairingCode, page_url: tab.url, page_title: hints.pageTitle,
        storage_state: state,
        hints: {button_texts: hints.buttonTexts, success_texts: hints.successTexts,
          already_done_texts: hints.alreadyDoneTexts, resource_hosts: hints.resourceHosts}}),
    }).catch(() => {
      throw new Error("无法连接签到助手。请确认助手地址能在这个浏览器中打开，再生成新链接重试。");
    });
    const payload = await response.json();
    if (!response.ok || payload.error) throw new Error(payload.error || "连接失败，请回签到助手重新生成连接码。");
    pairingCode = "";
    if (payload.task_updated) {
      setStatus('原任务登录已修复，计划保持暂停。请回助手查看真实签到验证结果，成功后恢复原来的每日计划。');
      connectButton.textContent = '原任务已修复';
    } else if (payload.review_required) {
      setStatus('登录状态已暂存。此网站无法自动核对账号，请回助手原任务确认账号、保存并验证。');
      connectButton.textContent = '等待人工确认';
    } else if (payload.status === 'processing') {
      setStatus('助手正在核对原账号，请回原任务查看进度。不要重新提交登录状态。');
      connectButton.textContent = '正在核对';
    } else if (payload.task_created) {
      setStatus("识别完成，签到任务已自动添加并保持暂停。请回到签到助手验证规则。");
      connectButton.textContent = "已自动添加";
    } else {
      setStatus("登录状态已连接。可以关闭此弹窗，回到签到助手继续配置规则。");
      connectButton.textContent = "已连接";
    }
  } catch (error) {
    setStatus(error.message || "连接失败，请确认链接和登录状态后重试。", true);
  } finally {
    connectInProgress = false;
    pairingLink.disabled = false;
    connectButton.disabled = !activePage || !destinationUrl || !pairingCode || isAssistant;
  }
}

function playwrightCookie(cookie) {
  const item = {
    name: cookie.name,
    value: cookie.value,
    domain: cookie.domain,
    path: cookie.path,
    expires: cookie.expirationDate ?? -1,
    httpOnly: cookie.httpOnly,
    secure: cookie.secure,
  };
  const sameSite = { strict: "Strict", lax: "Lax", no_restriction: "None" }[cookie.sameSite];
  if (sameSite) item.sameSite = sameSite;
  return item;
}

async function exportSession() {
  exportButton.disabled = true;
  try {
    const { tab, url } = await currentTab();
    if (url.protocol !== 'https:' || isAssistant) throw new Error('请在已登录的 HTTPS 目标网站导出会话。');
    const granted = await chrome.permissions.request({
      permissions: ["cookies"],
      origins: [url.origin + "/*"],
    });
    if (!granted) throw new Error("需要允許此網站的 Cookie 權限才能导出登录会话。");

    const [{ result: originData }] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: () => ({
        origin: location.origin,
        localStorage: Object.keys(localStorage).map((name) => ({
          name,
          value: localStorage.getItem(name),
        })),
        sessionStorageCount: sessionStorage.length,
      }),
    });
    const cookies = await chrome.cookies.getAll({ url: tab.url });
    if (cookies.length > 500) throw new Error("此网站的 Cookie 数量过多，暂不支持导出。");
    if (!cookies.length && !originData.localStorage.length) {
      const extra = originData.sessionStorageCount
        ? "检测到 sessionStorage 登录信息，当前导入流程不支持这种存储方式。"
        : "请确认你已在当前网站登录，并打开登录后的页面。";
      throw new Error("没有找到可导出的登录会话。" + extra);
    }
    const state = {
      cookies: cookies.map(playwrightCookie),
      origins: [{ origin: originData.origin, localStorage: originData.localStorage }],
    };
    const json = JSON.stringify(state, null, 2);
    if (new TextEncoder().encode(json).length > 512 * 1024) {
      throw new Error("登录会话文件超过 512 KiB，请清理网站存储后重试。");
    }
    const blob = new Blob([json], { type: "application/json" });
    const objectUrl = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = objectUrl;
    anchor.download = url.hostname + "-session.json";
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    const warning = originData.sessionStorageCount
      ? " 注意：此网站还使用 sessionStorage，当前文件不包含它，导入后可能仍需单独适配。"
      : "";
    setStatus("会话文件已下载。接着回到签到助手上传该文件。" + warning);
  } catch (error) {
    setStatus(error.message || "导出失败，请确认网站已登录后重试。", true);
  } finally {
    exportButton.disabled = false;
  }
}

exportButton.addEventListener("click", exportSession);
bindButton.addEventListener('click', bindAssistant);
forgetButton.addEventListener('click', async () => {
  if (connectInProgress) return;
  await chrome.storage.local.remove('assistantOrigin');
  pairingLink.value = '';
  await loadPage();
  setStatus('助手地址已解除绑定。已保存的任务不受影响。');
});
refreshButton.addEventListener('click', refreshRequests);
requestChoice.addEventListener('change', () => useRequest(requests.find(item => item.id === requestChoice.value)));
pairingLink.addEventListener("input", updatePairingLink);
connectButton.addEventListener("click", connectSession);
loadPage();
