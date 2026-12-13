// The two standard editions keep their original hero actions.
(() => {
  if (new URLSearchParams(location.search).get('ira') !== '1') return;
  const actions = document.querySelector('a[href="#launch"].pill, .hero .actions a').parentElement;
  const card = document.createElement('aside');
  card.className = 'ira-welcome';
  card.setAttribute('aria-label', 'Welcome from Ira');
  card.innerHTML = `
    <img src="assets/ira/ira/warm.webp" width="85" height="85" alt="Ira">
    <div><strong>Hi, I’m Ira.</strong>
      <div>Where would you like to run Sabha?</div>
      <div class="ira-paths">
        <a href="#launch">Colab <span>↓</span></a>
        <a href="#launch">Kaggle <span>↓</span></a>
      </div>
    </div>
    <button aria-label="Dismiss welcome">×</button>`;
  actions.before(card);
  actions.hidden = true;
  const portrait = card.querySelector('img');
  const motion = !matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (motion) {
    const blink = new Image();
    blink.src = 'assets/ira/ira/blink.webp';
    blink.onload = () => setTimeout(() => {
      portrait.src = blink.src;
      setTimeout(() => portrait.src = 'assets/ira/ira/warm.webp', 130);
    }, 1650);
  }
  function dismiss() {
    card.remove();
    actions.hidden = false;
  }
  card.querySelector('button').onclick = () => {
    dismiss();
    actions.querySelector('a').focus({preventScroll:true});
  };
  card.querySelectorAll('a').forEach((link, i) => {
    link.onclick = () => {
      const choice = document.querySelectorAll('#platform button, #platforms button')[i];
      choice.click();
      dismiss();
      choice.focus({preventScroll:true});
    };
  });
})();
