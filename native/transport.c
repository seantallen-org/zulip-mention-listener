#include <curl/curl.h>
#include <openssl/ssl.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

typedef size_t (*write_body)(char *, size_t, size_t, void *);

struct response {
  CURL *curl;
  int read_bad_request;
};

static size_t read_header(char *data, size_t size, size_t count, void *userdata)
{
  struct response *response = userdata;
  size_t length = size * count;
  if ((length == 2 && memcmp(data, "\r\n", 2) == 0) ||
      (length == 1 && data[0] == '\n')) {
    long status = 0;
    curl_easy_getinfo(response->curl, CURLINFO_RESPONSE_CODE, &status);
    if (status >= 300 && status != 429 && !(response->read_bad_request && status == 400))
      return 0;
  }
  return length;
}

static CURLcode configure_tls(CURL *curl, void *context, void *unused)
{
  (void)curl;
  (void)unused;
  /* HTTP/1.0 permits an EOF-delimited response. libcurl still checks an
     explicit Content-Length when the peer omits the TLS close notification. */
  SSL_CTX_set_options(context, SSL_OP_IGNORE_UNEXPECTED_EOF);
  return CURLE_OK;
}

int zml_bound(void);
int zml_bind_changed(void);

static int binding_progress(void *unused, curl_off_t a, curl_off_t b,
                            curl_off_t c, curl_off_t d)
{
  (void)unused; (void)a; (void)b; (void)c; (void)d;
  return zml_bind_changed();
}

int zml_request(const char *url, const char *auth, const char *ca,
                const char *form, int read_bad_request, write_body append, void *body)
{
  CURL *curl = curl_easy_init();
  if (!curl) return -4;
  struct curl_slist *headers = curl_slist_append(NULL, auth);
  int result = -4;
  if (!headers) goto done;
#define SET(option, value) \
  do { if (curl_easy_setopt(curl, option, value) != CURLE_OK) goto done; } while (0)
  if (zml_bound()) {
    SET(CURLOPT_XFERINFOFUNCTION, binding_progress);
    SET(CURLOPT_NOPROGRESS, 0L);
  }
  SET(CURLOPT_URL, url);
  SET(CURLOPT_PROTOCOLS_STR, "https");
  const char *proxy = getenv("https_proxy");
  if (!proxy) proxy = getenv("HTTPS_PROXY");
  SET(CURLOPT_PROXY, proxy ? proxy : "");
  SET(CURLOPT_HTTPHEADER, headers);
  SET(CURLOPT_FOLLOWLOCATION, 0L);
  SET(CURLOPT_SSL_VERIFYHOST, 2L);
  SET(CURLOPT_SSL_VERIFYPEER, 1L);
  SET(CURLOPT_NOSIGNAL, 1L);
  SET(CURLOPT_CONNECTTIMEOUT, 90L);
  SET(CURLOPT_LOW_SPEED_LIMIT, 1L);
  SET(CURLOPT_LOW_SPEED_TIME, 90L);
  SET(CURLOPT_USERAGENT, "zulip-mention-listener/0.1");
  struct response response = { curl, read_bad_request };
  SET(CURLOPT_SUPPRESS_CONNECT_HEADERS, 1L);
  SET(CURLOPT_HEADERFUNCTION, read_header);
  SET(CURLOPT_HEADERDATA, &response);
  SET(CURLOPT_WRITEFUNCTION, append);
  SET(CURLOPT_WRITEDATA, body);
  if (form) SET(CURLOPT_POSTFIELDS, form);
  if (ca) {
    SET(CURLOPT_CAINFO, ca);
    SET(CURLOPT_CAPATH, NULL);
  } else {
    const char *file = getenv("SSL_CERT_FILE");
    const char *dir = getenv("SSL_CERT_DIR");
#ifdef _WIN32
    if ((!file || !*file) && (!dir || !*dir))
      SET(CURLOPT_SSL_OPTIONS, (long)CURLSSLOPT_NATIVE_CA);
#endif
    if (file && *file) SET(CURLOPT_CAINFO, file);
    if (dir && *dir) SET(CURLOPT_CAPATH, dir);
  }
  const char *tls = curl_version_info(CURLVERSION_NOW)->ssl_version;
  if (tls && strncmp(tls, "OpenSSL/", 8) == 0)
    SET(CURLOPT_SSL_CTX_FUNCTION, configure_tls);
  CURLcode status = curl_easy_perform(curl);
  long http = 0;
  curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &http);
  if (status == CURLE_PEER_FAILED_VERIFICATION) result = -2;
  else if (status == CURLE_SSL_CACERT_BADFILE) result = -3;
  else if (status == CURLE_OK) result = (int)http;
  else if ((http >= 300) && !(read_bad_request && http == 400) && (http != 429)) result = (int)http;
  else result = -1;
done:
  curl_slist_free_all(headers);
  curl_easy_cleanup(curl);
  return result;
}
