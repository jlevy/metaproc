export function render(container, context) {
  container.textContent = context.path;
}

window.metabrowser.registerView("sample-doc", "preview", { render });
