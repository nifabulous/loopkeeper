(() => {
  'use strict';

  const hostedCheckPresentation = (status) => {
    const normalized = String(status || '').toLowerCase().replace(/[^a-z0-9-]/g, '-');
    if (['success', 'passed', 'approved', 'complete', 'completed'].includes(normalized)) return {className: 'pill-ok', symbol: '✓'};
    if (['failure', 'failed', 'error', 'cancelled', 'timed-out'].includes(normalized)) return {className: 'pill-bad', symbol: '!'};
    if (['pending', 'queued', 'in-progress', 'waiting', 'neutral'].includes(normalized)) return {className: 'pill-warn', symbol: '◷'};
    return {className: 'pill-neutral', symbol: '?'};
  };

  if (typeof window !== 'undefined') window.loopkeeperHostedCheckPresentation = hostedCheckPresentation;
  if (typeof module !== 'undefined') module.exports = {hostedCheckPresentation};
})();
