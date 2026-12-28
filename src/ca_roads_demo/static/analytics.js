// Cloudflare Web Analytics, loaded only for people. Search crawlers run
// this page's scripts too, and Microsoft's alone made up most of the
// visits Cloudflare counted (its "exclude bots" filter misses them).
// A letter before "bot" keeps phones named Cubot in the count.
(function () {
  if (navigator.webdriver ||
      /(^|[^u])bot|crawl|spider|slurp|headless|webindexer/i.test(navigator.userAgent)) return;
  var s = document.createElement('script');
  s.defer = true;
  s.src = 'https://static.cloudflareinsights.com/beacon.min.js';
  s.setAttribute('data-cf-beacon', '{"token": "d2d77aff6dfe4462b09ca501c9151de4"}');
  document.head.appendChild(s);
})();
