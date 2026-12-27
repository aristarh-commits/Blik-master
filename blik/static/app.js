// Пока заметка разбирается или карточка отправляется, обновляем страницу сами.
const typing = () => {
  const field = document.activeElement;
  const started = [...document.querySelectorAll("main textarea")].some((area) => area.value !== area.defaultValue);
  return started || (field && field.matches("input, textarea, select")) || document.querySelector("main details[open]");
};

async function refresh() {
  if (!document.querySelector("main[data-refresh]")) return;
  if (!document.hidden && !typing()) {
    try {
      const response = await fetch(location.href, { cache: "no-store" });
      if (response.ok && !response.redirected && !typing()) {
        const fresh = new DOMParser().parseFromString(await response.text(), "text/html").querySelector("main");
        document.querySelector("main").replaceWith(document.adoptNode(fresh));
      }
    } catch { /* связи нет, попробуем в следующий раз */ }
  }
  setTimeout(refresh, 3000);
}
setTimeout(refresh, 2000);

// Второе нажатие, пока первое ещё выполняется, ничего не отправит.
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (form.dataset.sent) return event.preventDefault();
  form.dataset.sent = "1";
  setTimeout(() => delete form.dataset.sent, 5000);
});
