// The password can be read back before it is sent. Without this script the button stays hidden.
for (const button of document.querySelectorAll('.show')) {
  const field = button.previousElementSibling;
  const say = shown => { field.type = shown ? 'text' : 'password'; button.textContent = shown ? 'Hide' : 'Show'; button.setAttribute('aria-label', (shown ? 'Hide' : 'Show') + ' password'); };
  say(false); button.hidden = field.disabled;
  button.addEventListener('click', () => { say(field.type === 'password'); field.focus(); });
  field.form.addEventListener('submit', () => say(false)); // or a browser saves it as ordinary text
}
