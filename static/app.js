const token = new URLSearchParams(location.search).get('token') || '';
const statusElement = document.getElementById('status');
const listElement = document.getElementById('photo-list');
const selectedButton = document.getElementById('import-selected');
const allButton = document.getElementById('import-all');
const outgoingInput = document.getElementById('outgoing-files');
const queueButton = document.getElementById('queue-files');
const outgoingStatus = document.getElementById('outgoing-status');
let photos = [];

document.getElementById('iphone-link').href = '/iphone?token=' + encodeURIComponent(token);
document.getElementById('iphone-token').textContent = token;

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: {
      'X-Transfer-Token': token,
      ...(options.headers || {}),
    },
  });
  const value = await response.json().catch(() => ({ error: 'Request failed' }));
  if (!response.ok) {
    throw new Error(value.error || 'Request failed');
  }
  return value;
}

function formatSize(bytes) {
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

function updateButtons() {
  const hasPhotos = photos.length > 0;
  selectedButton.disabled = !hasPhotos || !listElement.querySelector('input:checked');
  allButton.disabled = !hasPhotos;
  queueButton.disabled = outgoingInput.files.length === 0;
}

function renderPhotos() {
  listElement.replaceChildren();
  if (!photos.length) {
    const empty = document.createElement('p');
    empty.textContent = 'No photos found. Connect and trust the iPhone, then try again.';
    listElement.append(empty);
    updateButtons();
    return;
  }
  photos.forEach((photo) => {
    const label = document.createElement('label');
    label.className = 'photo-row';
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.value = photo.relative_path;
    checkbox.addEventListener('change', updateButtons);
    const name = document.createElement('span');
    name.textContent = photo.relative_path;
    const size = document.createElement('small');
    size.textContent = formatSize(photo.size);
    label.append(checkbox, name, size);
    listElement.append(label);
  });
  updateButtons();
}

async function loadOutgoing() {
  try {
    const value = await api('/api/outgoing');
    const list = document.getElementById('outgoing-list');
    list.replaceChildren();
    if (!value.items.length) {
      const empty = document.createElement('p');
      empty.textContent = 'The iPhone queue is empty.';
      list.append(empty);
    } else {
      value.items.forEach((item) => {
        const row = document.createElement('div');
        row.className = 'photo-row';
        const name = document.createElement('span');
        name.textContent = item.name;
        const size = document.createElement('small');
        size.textContent = formatSize(item.size);
        row.append(name, size);
        list.append(row);
      });
    }
    outgoingStatus.textContent = value.items.length + ' file(s) waiting for the iPhone';
  } catch (error) {
    outgoingStatus.textContent = error.message;
  }
}

async function loadPhotos() {
  statusElement.textContent = 'Checking iPhone…';
  selectedButton.disabled = true;
  allButton.disabled = true;
  try {
    const status = await api('/api/status');
    document.getElementById('destination').textContent = 'Import destination: ' + status.destination;
    document.getElementById('iphone-server').textContent = status.iphone_server || 'Unavailable';
    await loadOutgoing();
    if (!status.usb.connected && !status.usb.mounted) {
      statusElement.textContent = status.usb.error || 'iPhone is not connected';
      photos = [];
      renderPhotos();
      return;
    }
    const value = await api('/api/photos');
    photos = value.photos;
    statusElement.textContent = photos.length + ' photo(s) found';
    renderPhotos();
  } catch (error) {
    statusElement.textContent = error.message;
    photos = [];
    renderPhotos();
  }
}

async function importPhotos(files) {
  if (!files.length) return;
  selectedButton.disabled = true;
  allButton.disabled = true;
  statusElement.textContent = 'Importing…';
  try {
    const value = await api('/api/import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ files }),
    });
    statusElement.textContent = value.copied.length + ' photo(s) copied to ' + document.getElementById('destination').textContent.replace('Import destination: ', '');
    await loadPhotos();
  } catch (error) {
    statusElement.textContent = error.message;
    updateButtons();
  }
}

async function queueOutgoing() {
  const files = Array.from(outgoingInput.files);
  if (!files.length) return;
  const body = new FormData();
  files.forEach((file) => body.append('files', file, file.name));
  queueButton.disabled = true;
  outgoingStatus.textContent = 'Adding files…';
  try {
    const value = await api('/api/outgoing', { method: 'POST', body });
    outgoingInput.value = '';
    outgoingStatus.textContent = value.items.length + ' file(s) added to the queue';
    await loadOutgoing();
  } catch (error) {
    outgoingStatus.textContent = error.message;
  } finally {
    updateButtons();
  }
}

outgoingInput.addEventListener('change', updateButtons);
queueButton.addEventListener('click', queueOutgoing);
document.getElementById('refresh').addEventListener('click', loadPhotos);
selectedButton.addEventListener('click', () => {
  const files = Array.from(listElement.querySelectorAll('input:checked')).map((input) => input.value);
  importPhotos(files);
});
allButton.addEventListener('click', () => importPhotos(photos.map((photo) => photo.relative_path)));
loadPhotos();
