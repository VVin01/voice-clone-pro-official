/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./app/webapp/static/index.html",
    "./app/webapp/static/js/app.js",
    "./app/webapp/static/js/admin.js"
  ],
  corePlugins: {
    preflight: false
  },
  theme: {
    extend: {}
  },
  plugins: []
};
