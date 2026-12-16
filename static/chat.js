// ============================
// MODALS
// ============================
let chatOpen = false;
function toggleChat() {
  chatOpen = !chatOpen;
  document.getElementById('chat-panel').classList.toggle('open', chatOpen);
  if (chatOpen) document.getElementById('chat-input').focus();
  else document.getElementById('chat-fab').focus();
  document.getElementById('chat-fab').setAttribute('aria-expanded', String(chatOpen));
}

function clearChat() {
  document.getElementById('chat-messages').innerHTML = '<div class="chat-msg bot">對話已清除，隨時可以開始新的對話 </div>';
  currentChatbotId = null;
  showToast('對話已清除', 'info');
}

function renderMarkdown(text) {
  // Escape the entire model response before adding the few tags we control.
  return escapeRoutingText(text)
    .replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>')
    .replace(/\*(.*?)\*/g, '<em>$1</em>')
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/^[-•]\s+(.+)/gm, '• $1')
    .replace(/^(\d+)\.\s+(.+)/gm, '$1. $2');
}

async function sendChat() {
  const input = document.getElementById('chat-input');
  const msg = input.value.trim();
  if (!msg) return;
  input.value = '';
  const messagesDiv = document.getElementById('chat-messages');
  const sendBtn = document.getElementById('chat-send-btn');
  const userMessage = document.createElement('div');
  userMessage.className = 'chat-msg user'; userMessage.textContent = msg;
  messagesDiv.appendChild(userMessage);
  messagesDiv.scrollTop = messagesDiv.scrollHeight;

  const typing = document.createElement('div');
  typing.className = 'chat-msg bot';
  const spinner = document.createElement('div');
  spinner.className = 'spinner';
  spinner.style.cssText = 'width:14px;height:14px;border-width:2px;display:inline-block;vertical-align:middle;margin-right:8px';
  typing.append(spinner, document.createTextNode('思考中...'));
  messagesDiv.appendChild(typing);
  messagesDiv.scrollTop = messagesDiv.scrollHeight;
  sendBtn.disabled = true;

  const body = { message: msg };
  if (currentChatbotId) body.conversation_id = currentChatbotId;
  const res = await apiCall('/chat', 'POST', body);
  typing.remove();

  if (res.status === 'success') {
    if (res.conversation_id) currentChatbotId = res.conversation_id;
    const reply = document.createElement('div');
    reply.className = 'chat-msg bot';
    reply.innerHTML = renderMarkdown(res.reply);
    messagesDiv.appendChild(reply);
  } else {
    const error = document.createElement('div');
    error.className = 'chat-msg bot'; error.style.color = 'var(--red-400)';
    error.textContent = `⚠ ${res.message || '暫時無法回覆'}`;
    messagesDiv.appendChild(error);
  }
  messagesDiv.scrollTop = messagesDiv.scrollHeight;
  sendBtn.disabled = false;
  input.focus();
}
