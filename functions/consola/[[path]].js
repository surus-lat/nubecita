export async function onRequest(context) {
  const url = new URL(context.request.url);
  // Cambiar el host al tunnel UNRN
  url.hostname = '5ceaf725-e2b5-4c35-af2e-d9e132c9d1f9.cfargotunnel.com';
  url.pathname = url.pathname.replace('/consola', '');

  return fetch(url.toString(), context.request);
}
