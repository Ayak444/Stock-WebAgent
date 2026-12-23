// ============================
// LANDING PAGE & GSAP ANIMATIONS
// ============================
let landingAnimationDone = false;

function initLanding() {
  if (document.getElementById('landing')?.hidden) return;
  if (typeof gsap === 'undefined' || window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  try {
    const media = gsap.matchMedia();
    media.add('(prefers-reduced-motion: no-preference)', () => {
      gsap.fromTo('.landing-nav, .hero-elem', {y: 12, opacity: 0}, {
        y: 0, opacity: 1, duration: .45, stagger: .04, ease: 'power2.out', clearProps: 'transform,opacity'
      });
    }, document.getElementById('landing'));
  } catch (_) {
    document.querySelectorAll('.landing-nav, .hero-elem').forEach(element => {
      element.style.removeProperty('opacity'); element.style.removeProperty('transform');
    });
  }
}

let homeEntrancePlayed = false;
function revealHomeOnce() {
  if (homeEntrancePlayed) return;
  homeEntrancePlayed = true;
  if (typeof gsap === 'undefined' || window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  try {
    const media = gsap.matchMedia();
    media.add('(prefers-reduced-motion: no-preference)', () => {
      gsap.fromTo('#page-war .home-intro, #page-war #rankings-bar', {y: 10, opacity: 0}, {
        y: 0, opacity: 1, duration: .4, stagger: .05, ease: 'power2.out', clearProps: 'transform,opacity'
      });
    }, document.getElementById('page-war'));
  } catch (_) {
    document.querySelectorAll('#page-war .home-intro, #page-war #rankings-bar').forEach(element => {
      element.style.removeProperty('opacity'); element.style.removeProperty('transform');
    });
  }
}

function scrollToFeatures() {
  document.getElementById('features').scrollIntoView({ behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
}

function startJourney() {
  if (typeof closeAbout === 'function') closeAbout();
  else enterDashboard();
}

function enterDashboard() {
  if (landingAnimationDone) return;
  landingAnimationDone = true;
  const landing = document.getElementById('landing');
  const app = document.querySelector('.app');
  let entered = false;
  const forceEntry = () => {
    if (entered) return;
    entered = true;
    if (landing) { landing.style.display = 'none'; landing.hidden = true; }
    if (app) {
      app.hidden = false;
      app.inert = false;
      app.style.display = '';
      app.classList.add('active');
    }
    revealHomeOnce();
  };
  if (typeof gsap === 'undefined' || window.matchMedia('(prefers-reduced-motion: reduce)').matches) { forceEntry(); return; }
  // Animation never gates entry or any data request; this guard also covers CDN failure.
  setTimeout(forceEntry, 650);
  try {
    gsap.to(landing, {y: -16, opacity: 0, duration: .4, ease: 'power2.out', onComplete: forceEntry});
  } catch (_) { forceEntry(); }
}

// ============================
// KEYBOARD SHORTCUTS
// ============================
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    if (chatOpen) toggleChat();
    document.querySelectorAll('.modal-backdrop.open').forEach(m => closeModal(m.id));
    if (document.getElementById('sidebar').classList.contains('open')) toggleSidebar();
    return;
  }
  if (document.querySelector('.modal-backdrop.open')) return;
  if (!document.getElementById('landing').hidden) return;
  // Don't trigger shortcuts when typing in inputs
  if (e.target.isContentEditable || e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA' || e.target.tagName === 'SELECT') return;

  const pageKeys = { '1': 'war', '2': 'stress', '3': 'tech', '4': 'kline', '5': 'backtest', '6': 'news', '7': 'sentiment', '8': 'insights', '9': 'screener' };

  if (pageKeys[e.key]) { navigateTo(pageKeys[e.key]); e.preventDefault(); }
  else if (e.key === '/') { navigateTo('war'); document.getElementById('quick-search-input').focus(); e.preventDefault(); }
  else if (e.key === 'c' || e.key === 'C') { toggleChat(); e.preventDefault(); }
});

// ============================
// INIT
// ============================
// Let quotes paint first. Scrolling towards the news section starts its
// request early, and the timer covers readers who stay above the fold.
function scheduleHomeNews() {
  if (typeof IntersectionObserver === 'undefined') return fetchHomeNews();
  const news = document.getElementById('war-news');
  if (!news) return;
  const load = () => {
    observer.disconnect();
    clearTimeout(timer);
    // A manual refresh may already have replaced the initial placeholder.
    if (news.querySelector('.home-empty')) fetchHomeNews();
  };
  const observer = new IntersectionObserver(entries => {
    if (entries.some(entry => entry.isIntersecting)) load();
  }, {rootMargin: '300px'});
  const timer = setTimeout(load, 2500);
  observer.observe(news);
}

function init() {
  fetchRankings();
  if (typeof initializeWebSocket === 'function') initializeWebSocket();
  if (typeof initWorkspace === 'function') initWorkspace();
  fetchHomeOverview();
  fetchStockNames();
  scheduleHomeNews();
  updateAuthUI();
  restoreAuth();

  initLanding();

  fetchMarketStatus();
  updateClock();
  setInterval(updateClock, 1000);
  setInterval(fetchMarketStatus, 60000);
}

document.addEventListener('DOMContentLoaded', init, {once: true});

// Optional typography and motion must not hold the dashboard load event.
if (typeof window !== 'undefined') {
  window.addEventListener('load', () => {
    setTimeout(fetchMarketCalendar, 150);
    setTimeout(checkHealth, 300);
    const extras = document.getElementById('home-enhancements');
    if (extras) document.head.append(document.importNode(extras.content, true));
  }, {once: true});
}
