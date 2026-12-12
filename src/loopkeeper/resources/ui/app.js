(() => {
  const token = window.location.hash.slice(1);
  let csrf = '';
  window.history.replaceState(null, '', window.location.pathname + window.location.search);

  const headers = () => ({'X-Loopkeeper-Token': token});
  fetch('/api/v1/bootstrap', {headers: headers()})
    .then(response => response.ok ? response.json() : Promise.reject(new Error('dashboard bootstrap failed')))
    .then(data => {
      csrf = data.csrf;
      return fetch('/api/v1/health', {headers: headers()});
    })
    .then(response => response.json())
    .then(data => {
      document.documentElement.dataset.loopkeeperReady = data.status === 'ok' ? 'true' : 'false';
    })
    .catch(() => {
      document.documentElement.dataset.loopkeeperReady = 'false';
    });

  window.loopkeeperRequest = (path, options = {}) => {
    const request = {...options, headers: {...headers(), ...(options.headers || {})}};
    if (request.method && request.method !== 'GET') request.headers['X-Loopkeeper-CSRF'] = csrf;
    return fetch(path, request);
  };
})();
