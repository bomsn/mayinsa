// A form that was sent stays sent: its button can't be pressed again and says what is happening until the next
// page is here. Without this script the form still sends; the server takes a second one for what it is.
for (const form of document.forms) {
  const button = form.querySelector('button[type=submit]'), words = button.textContent;
  form.addEventListener('submit', event => {
    if (form.dataset.sent) return event.preventDefault();
    form.dataset.sent = '1';
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
    button.textContent = button.dataset.busy || words;
    for (const field of form.querySelectorAll('input:not([type=hidden])')) field.readOnly = true;
  });
  // Back in the browser shows the page as it was left, so it is made ready again.
  addEventListener('pageshow', () => {
    delete form.dataset.sent;
    button.disabled = false;
    button.removeAttribute('aria-busy');
    button.textContent = words;
    for (const field of form.querySelectorAll('input:not([type=hidden])')) field.readOnly = false;
  });
}
