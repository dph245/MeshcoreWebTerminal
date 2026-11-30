// Apply the server-rendered theme before the stylesheet loads.
function applyTheme(value) {
  const themes = {'dark-green': '#101614', 'dark-blue': '#0d1523', light: '#f3f6fa'};
  const theme = Object.hasOwn(themes, value) ? value : 'dark-green';
  document.documentElement.dataset.theme = theme;
  document.querySelector('meta[name="theme-color"]').content = themes[theme];
  const select = document.getElementById('theme-select');
  if (select) select.value = theme;
}
applyTheme(document.documentElement.dataset.theme);
