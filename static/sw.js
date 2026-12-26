/* Service worker mínimo da Hamburgueria: só Web Push (sem cache,
   pra nunca servir tela velha do caixa/cardápio). */
self.addEventListener("install", function () { self.skipWaiting(); });
self.addEventListener("activate", function (event) {
  event.waitUntil(self.clients.claim());
});
/* Sem respondWith: o navegador busca tudo na rede, como antes. */
self.addEventListener("fetch", function () {});

self.addEventListener("push", function (event) {
  var dados = {};
  try { dados = event.data ? event.data.json() : {}; } catch (e) {
    dados = { title: "🍔 Hamburgueria", body: event.data ? event.data.text() : "" };
  }
  var titulo = dados.title || "🍔 Hamburgueria";
  event.waitUntil(self.registration.showNotification(titulo, {
    body: dados.body || "",
    icon: "/static/icons/icon-192.png",
    badge: "/static/icons/icon-192.png",
    tag: dados.tag || "hamburgueria",
    renotify: true,
    vibrate: [200, 100, 200],
    data: { url: dados.url || "/caixa" }
  }));
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var url = (event.notification.data && event.notification.data.url) || "/caixa";
  event.waitUntil(
    clients.matchAll({ type: "window", includeUncontrolled: true })
      .then(function (janelas) {
        for (var i = 0; i < janelas.length; i++) {
          if (janelas[i].url.indexOf("/caixa") !== -1 && "focus" in janelas[i]) {
            return janelas[i].focus();
          }
        }
        return clients.openWindow(url);
      })
  );
});
