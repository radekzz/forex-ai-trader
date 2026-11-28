//+------------------------------------------------------------------+
//| Diagnostic: checks which bridge URLs WebRequest accepts.         |
//+------------------------------------------------------------------+
#property script_show_inputs false
void Probe(string url)
  {
   char data[], result[];
   string rh;
   ResetLastError();
   int code = WebRequest("GET", url, "", 3000, data, result, rh);
   int err = GetLastError();
   string line = url + " -> http " + IntegerToString(code) + " err " + IntegerToString(err) + " body " + CharArrayToString(result, 0, 80);
   Print(line);
   int h = FileOpen("ForexAITrader\\webrequest_probe.txt", FILE_READ | FILE_WRITE | FILE_TXT | FILE_COMMON | FILE_ANSI);
   if(h != INVALID_HANDLE) { FileSeek(h, 0, SEEK_END); FileWriteString(h, line + "\n"); FileClose(h); }
  }
void OnStart()
  {
   Probe("http://127.0.0.1:8765/health");
   Probe("http://localhost:8765/health");
   Probe("https://www.mql5.com");
  }
