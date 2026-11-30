//+------------------------------------------------------------------+
//| ForexAITrader.mq5                                                |
//| Demo-only execution bridge for the Forex AI Trader project.      |
//|                                                                  |
//| Risk limits are enforced HERE, independently of Python. Python   |
//| can only send candidate signals; it cannot relax any limit.      |
//+------------------------------------------------------------------+
#property copyright "Forex AI Trader"
#property version   "1.00"
#property description "Demo-only EA: localhost JSON bridge, independent risk manager, one-time smoke test."

#include <Trade\Trade.mqh>

//--- hard caps compiled into the EA: inputs can only be MORE restrictive
#define HARD_MAX_RISK_PERCENT        1.0
#define HARD_MAX_DAILY_LOSS_PERCENT  2.0
#define HARD_MAX_DRAWDOWN_PERCENT    10.0
#define HARD_MAX_OPEN_POSITIONS      3
#define HARD_MAX_SPREAD_POINTS       50
#define HARD_MAX_SMOKE_HOLD_SECONDS  60
#define EA_VERSION                   "1.10"

enum ENUM_BRIDGE_TRANSPORT
  {
   BRIDGE_FILE = 0,   // Common Files directory (default; no terminal whitelist needed)
   BRIDGE_HTTP = 1    // WebRequest to localhost (URL must be whitelisted in terminal options)
  };

//--- bridge
input ENUM_BRIDGE_TRANSPORT InpTransport = BRIDGE_FILE;
input string InpApiBase              = "http://127.0.0.1:8765";
input string InpApiToken             = "";
input int    InpHttpTimeoutMs        = 3000;
input int    InpTimerSeconds         = 2;
input int    InpBarsToSend           = 300;
input ENUM_TIMEFRAMES InpTimeframe   = PERIOD_M15;
//--- identity / permissions
input long   InpMagic                = 26112701;
input bool   InpAllowStrategyTrading = false;   // strategy-driven orders (off until a strategy is validated)
input bool   InpAllowSmokeTest       = true;    // one-time technical smoke test
input bool   InpKillSwitch           = false;   // emergency: block all new orders
//--- independent risk limits
input double InpRiskPercent          = 0.25;
input double InpMaxDailyLossPercent  = 1.0;
input double InpMaxDrawdownPercent   = 5.0;
input int    InpMaxOpenPositions     = 1;
input int    InpMaxSpreadPoints      = 30;
input double InpMinFreeMarginPercent = 50.0;
input int    InpMinSlPoints          = 50;
input int    InpMaxSlPoints          = 1000;
input int    InpDeviationPoints      = 10;
input int    InpMaxTickAgeSeconds    = 120;
//--- symbols strategy orders may use (each still passes every EA risk check); the smoke test uses the chart symbol only
input string InpTradeSymbols         = "EURUSD,GBPUSD,USDJPY";
//--- live data streaming (market data for paper trading / strategy evaluation)
input string InpStreamSymbols        = "EURUSD,GBPUSD,USDJPY";
input string InpStreamTimeframes     = "M15,H1,H4";
//--- economic calendar export (MT5 built-in calendar; read-only)
input string InpCalendarCurrencies   = "USD,EUR,GBP,JPY";
input int    InpCalendarHistoryYears = 5;
input int    InpCalendarEveryMinutes = 10;      // 0 disables the export
//--- automatic broker history export (read-only; Common Files\ForexAITrader\history, converted to Parquet by Python)
input string InpHistorySymbols       = "EURUSD,GBPUSD,USDJPY";
input string InpHistoryTimeframes    = "M15,H1,H4";
input int    InpHistoryYears         = 5;
input string InpHistoryExtraSymbols  = "";      // research-only symbols (exported, not streamed or traded)
input string InpHistoryExtraTimeframes = "H4,D1";
input int    InpHistoryEveryHours    = 24;      // 0 disables the export
//--- tester-only baseline (WebRequest is unavailable in Strategy Tester)
input int    InpTesterFastMA         = 10;
input int    InpTesterSlowMA         = 30;
input int    InpTesterSlPoints       = 200;
input int    InpTesterTpPoints       = 300;

CTrade   g_trade;
string   g_sym;
string   g_ctx;            // symbol of the signal / position being handled (order functions and reports use it)
ulong    g_wTickets[];     // own positions seen on the previous timer tick (broker-side close detection)
long     g_wPosIds[];
string   g_wComments[], g_wSyms[], g_wSides[];
double   g_wVols[];
bool     g_wInit = false;
bool     g_tester = false;
string   g_processed[];
string   g_pendingReports[];
datetime g_lastHeartbeat = 0;
datetime g_lastAccount   = 0;
int      g_srvOffset     = 0;
int      g_maFast = INVALID_HANDLE, g_maSlow = INVALID_HANDLE;
datetime g_testerLastBar = 0;
string   g_lastHttpError = "";
int      g_msgSeq        = 0;
datetime g_initTime      = 0;
string   g_streamKeys[];
datetime g_streamLast[];
string   g_calJobs[];
int      g_calNext       = -1;
datetime g_calLastRecent = 0;
bool     g_calHistDone   = false;
string   g_histJobs[];
int      g_histNext      = -1;    // -1 = idle
int      g_histAttempt   = 0;
datetime g_histLastRun   = 0;
int      g_histOk        = 0;

//+------------------------------------------------------------------+
//| Utilities                                                        |
//+------------------------------------------------------------------+
double EffRisk()      { return MathMin(InpRiskPercent, HARD_MAX_RISK_PERCENT); }
double EffDailyLoss() { return MathMin(InpMaxDailyLossPercent, HARD_MAX_DAILY_LOSS_PERCENT); }
double EffDrawdown()  { return MathMin(InpMaxDrawdownPercent, HARD_MAX_DRAWDOWN_PERCENT); }
int    EffMaxPos()    { return (int)MathMin(InpMaxOpenPositions, HARD_MAX_OPEN_POSITIONS); }
int    EffMaxSpread() { return (int)MathMin(InpMaxSpreadPoints, HARD_MAX_SPREAD_POINTS); }

string JEsc(string s)
  {
   StringReplace(s, "\\", "\\\\");
   StringReplace(s, "\"", "\\\"");
   StringReplace(s, "\n", " ");
   StringReplace(s, "\r", " ");
   StringReplace(s, "\t", " ");
   for(int i = 0; i < StringLen(s); i++)
      if(StringGetCharacter(s, i) < 32)
         StringSetCharacter(s, i, ' ');
   return s;
  }
string JS(string k, string v)            { return "\"" + k + "\":\"" + JEsc(v) + "\""; }
string JD(string k, double v, int d = 5) { return "\"" + k + "\":" + DoubleToString(MathIsValidNumber(v) ? v : 0.0, d); }
string JI(string k, long v)              { return "\"" + k + "\":" + IntegerToString(v); }
string JB(string k, bool v)              { return "\"" + k + "\":" + (v ? "true" : "false"); }

string IsoUtc(datetime t)
  {
   string s = TimeToString(t, TIME_DATE | TIME_SECONDS);   // yyyy.mm.dd hh:mi:ss
   StringReplace(s, ".", "-");
   StringReplace(s, " ", "T");
   return s + "Z";
  }

void UpdateServerOffset()
  {
   datetime srv = TimeTradeServer();
   datetime gmt = TimeGMT();
   if(srv > 0 && gmt > 0)
      g_srvOffset = (int)(MathRound((double)(srv - gmt) / 900.0) * 900);
  }
datetime ToUtc(datetime serverTime) { return serverTime - g_srvOffset; }

// The Strategy Tester must never touch the live Common Files folder (latches, KILL file, signal registry,
// execution reports): in the tester, files live in the agent's private sandbox instead.
int FileScope() { return MQLInfoInteger(MQL_TESTER) != 0 ? 0 : FILE_COMMON; }

void LogEvent(string level, string evt, string msg)
  {
   string line = "{" + JS("ts", IsoUtc(TimeGMT())) + "," + JS("level", level) + "," + JS("event", evt) + "," + JS("msg", msg) + "}";
   Print(line);
   int h = FileOpen("ForexAITrader\\ea_log.jsonl", FILE_READ | FILE_WRITE | FILE_TXT | FileScope() | FILE_ANSI);
   if(h != INVALID_HANDLE)
     {
      FileSeek(h, 0, SEEK_END);
      FileWriteString(h, line + "\n");
      FileClose(h);
     }
  }

// Account info is only trusted once the terminal has fully synchronized the account
// (a failed read of ACCOUNT_TRADE_MODE returns 0 == ACCOUNT_TRADE_MODE_DEMO, so it must never default to DEMO).
bool AccountSynced()
  {
   ResetLastError();
   long login = AccountInfoInteger(ACCOUNT_LOGIN);
   if(GetLastError() != 0 || login <= 0)
      return false;
   if(!TerminalInfoInteger(TERMINAL_CONNECTED))
      return false;
   return AccountInfoString(ACCOUNT_CURRENCY) != "" && AccountInfoDouble(ACCOUNT_BALANCE) > 0.0;
  }

string TradeModeStr()
  {
   if(!AccountSynced())
      return "UNKNOWN";
   ResetLastError();
   long m = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   if(GetLastError() != 0)
      return "UNKNOWN";
   if(m == ACCOUNT_TRADE_MODE_DEMO)
      return "DEMO";
   if(m == ACCOUNT_TRADE_MODE_CONTEST)
      return "CONTEST";
   return "REAL";
  }
bool IsDemo() { return TradeModeStr() == "DEMO"; }

//+------------------------------------------------------------------+
//| Persistent risk state (terminal global variables survive restart)|
//+------------------------------------------------------------------+
string GVName(string suffix) { return "FAT_" + IntegerToString(AccountInfoInteger(ACCOUNT_LOGIN)) + "_" + suffix; }

bool KillSwitchActive()
  {
   if(InpKillSwitch)
      return true;
   if(GlobalVariableCheck("FAT_KILL") && GlobalVariableGet("FAT_KILL") != 0.0)
      return true;
   if(FileIsExist("ForexAITrader\\KILL", FileScope()))
      return true;
   if(AccountInfoInteger(ACCOUNT_LOGIN) > 0 && GlobalVariableCheck(GVName("DDKILL")) && GlobalVariableGet(GVName("DDKILL")) != 0.0)
      return true;
   if(AccountInfoInteger(ACCOUNT_LOGIN) > 0 && FileIsExist(LatchFile("DDKILL"), FileScope()))
      return true;
   return false;
  }

// One-time smoke test, enforced by the EA itself: latched per login after the first successful open.
// Re-run only deliberately: delete global variable FAT_<login>_SMOKE_DONE (Tools > Global Variables, F3).
// Latches are mirrored to files in Common Files because terminal global variables expire after 4 weeks unused.
string LatchFile(string name) { return "ForexAITrader\\latch_" + IntegerToString(AccountInfoInteger(ACCOUNT_LOGIN)) + "_" + name; }
void WriteLatchFile(string name)
  {
   int h = FileOpen(LatchFile(name), FILE_WRITE | FILE_TXT | FileScope() | FILE_ANSI);
   if(h != INVALID_HANDLE)
     {
      FileWriteString(h, IsoUtc(TimeGMT()) + "\n");
      FileClose(h);
     }
  }
bool SmokeDone()
  {
   return (GlobalVariableCheck(GVName("SMOKE_DONE")) && GlobalVariableGet(GVName("SMOKE_DONE")) != 0.0) ||
          FileIsExist(LatchFile("SMOKE_DONE"), FileScope());
  }
void LatchSmokeDone()
  {
   GlobalVariableSet(GVName("SMOKE_DONE"), (double)TimeGMT());
   GlobalVariablesFlush();
   WriteLatchFile("SMOKE_DONE");
  }

void UpdateRiskState(double &dailyLossPct, double &drawdownPct)
  {
   dailyLossPct = 0.0;
   drawdownPct = 0.0;
   if(AccountInfoInteger(ACCOUNT_LOGIN) <= 0)
      return;
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   if(eq <= 0)
      return;
   double today = (double)((long)TimeTradeServer() / 86400);
   if(!GlobalVariableCheck(GVName("DAY")) || GlobalVariableGet(GVName("DAY")) != today)
     {
      GlobalVariableSet(GVName("DAY"), today);
      GlobalVariableSet(GVName("DAYEQ"), eq);
      GlobalVariablesFlush();
     }
   double dayEq = GlobalVariableGet(GVName("DAYEQ"));
   if(!GlobalVariableCheck(GVName("PEAK")) || GlobalVariableGet(GVName("PEAK")) < eq)
     {
      GlobalVariableSet(GVName("PEAK"), eq);
      GlobalVariablesFlush();
     }
   double peak = GlobalVariableGet(GVName("PEAK"));
   if(dayEq > 0)
      dailyLossPct = MathMax(0.0, (dayEq - eq) / dayEq * 100.0);
   if(peak > 0)
      drawdownPct = MathMax(0.0, (peak - eq) / peak * 100.0);
   if(drawdownPct >= EffDrawdown() && !(GlobalVariableCheck(GVName("DDKILL")) && GlobalVariableGet(GVName("DDKILL")) != 0.0))
     {
      GlobalVariableSet(GVName("DDKILL"), 1.0);   // latched: a restart does NOT reset it
      GlobalVariablesFlush();
      WriteLatchFile("DDKILL");
      LogEvent("CRITICAL", "drawdown_kill", "total drawdown limit reached, trading latched off");
     }
  }

//+------------------------------------------------------------------+
//| Processed signal registry (duplicate prevention, persisted)      |
//+------------------------------------------------------------------+
void LoadProcessed()
  {
   ArrayResize(g_processed, 0);
   int h = FileOpen("ForexAITrader\\processed_signals.txt", FILE_READ | FILE_TXT | FileScope() | FILE_ANSI);
   if(h == INVALID_HANDLE)
      return;
   while(!FileIsEnding(h))
     {
      string id = FileReadString(h);
      if(StringLen(id) > 0)
        {
         int n = ArraySize(g_processed);
         ArrayResize(g_processed, n + 1);
         g_processed[n] = id;
        }
     }
   FileClose(h);
  }
bool IsProcessed(string id)
  {
   for(int i = 0; i < ArraySize(g_processed); i++)
      if(g_processed[i] == id)
         return true;
   return false;
  }
void MarkProcessed(string id)
  {
   int n = ArraySize(g_processed);
   ArrayResize(g_processed, n + 1);
   g_processed[n] = id;
   int h = FileOpen("ForexAITrader\\processed_signals.txt", FILE_READ | FILE_WRITE | FILE_TXT | FileScope() | FILE_ANSI);
   if(h != INVALID_HANDLE)
     {
      FileSeek(h, 0, SEEK_END);
      FileWriteString(h, id + "\n");
      FileClose(h);
     }
  }

//+------------------------------------------------------------------+
//| HTTP transport (replaceable)                                     |
//+------------------------------------------------------------------+
// File transport: atomic write (tmp + move) into bridge\out; signals are read from bridge\in.
int FileTransport(string method, string path, string body, string &response)
  {
   response = "";
   if(method == "GET")
     {
      if(StringFind(path, "/signals") != 0)
         return 404;
      string psym = g_sym;
      int q = StringFind(path, "symbol=");
      if(q >= 0)
         psym = StringSubstr(path, q + 7);
      string fn = "ForexAITrader\\bridge\\in\\signals_" + psym + ".json";
      if(!FileIsExist(fn, FileScope()))
         return 404;
      int h = FileOpen(fn, FILE_READ | FILE_TXT | FileScope() | FILE_ANSI | FILE_SHARE_READ | FILE_SHARE_WRITE);
      if(h == INVALID_HANDLE)
         return -1;
      while(!FileIsEnding(h))
         response += FileReadString(h);
      FileClose(h);
      if(JGet(response, "token") != InpApiToken)
        {
         if(g_lastHttpError != "bad signal token")
            LogEvent("ERROR", "bridge", "signals file has invalid token; ignored");
         g_lastHttpError = "bad signal token";
         response = "";
         return 401;
        }
      return 200;
     }
   g_msgSeq++;
   string name = StringFormat("%I64d_%s_%I64d_%08d", (long)TimeGMT(), g_sym, ChartID(), g_msgSeq % 100000000);
   string tmp = "ForexAITrader\\bridge\\out\\" + name + ".tmp";
   string dst = "ForexAITrader\\bridge\\out\\" + name + ".json";
   string msg = "{" + JS("type", path) + "," + JS("token", InpApiToken) + ",\"body\":" + body + "}";
   int h2 = FileOpen(tmp, FILE_WRITE | FILE_TXT | FileScope() | FILE_ANSI);
   if(h2 == INVALID_HANDLE)
     {
      string e = "bridge file open failed, error " + IntegerToString(GetLastError());
      if(e != g_lastHttpError)
         LogEvent("ERROR", "bridge", e);
      g_lastHttpError = e;
      return -1;
     }
   FileWriteString(h2, msg);
   FileClose(h2);
   if(!FileMove(tmp, FileScope(), dst, FileScope() | FILE_REWRITE))
     {
      LogEvent("ERROR", "bridge", "bridge file move failed, error " + IntegerToString(GetLastError()));
      return -1;
     }
   g_lastHttpError = "";
   return 200;
  }

// Transport abstraction: every bridge message goes through here.
int Http(string method, string path, string body, string &response)
  {
   response = "";
   if(g_tester)
      return -1;
   if(InpTransport == BRIDGE_FILE)
      return FileTransport(method, path, body, response);
   char data[];
   char result[];
   string resHeaders;
   string headers = "Content-Type: application/json\r\nX-Auth-Token: " + InpApiToken + "\r\n";
   if(StringLen(body) > 0)
     {
      StringToCharArray(body, data, 0, WHOLE_ARRAY, CP_UTF8);
      ArrayResize(data, ArraySize(data) - 1);   // drop trailing NUL
     }
   ResetLastError();
   int code = WebRequest(method, InpApiBase + path, headers, InpHttpTimeoutMs, data, result, resHeaders);
   if(code == -1)
     {
      int err = GetLastError();
      string e = "WebRequest " + path + " failed, error " + IntegerToString(err);
      if(err == 4014)
         e += " (add " + InpApiBase + " to Tools > Options > Expert Advisors > Allow WebRequest)";
      if(e != g_lastHttpError)
         LogEvent("ERROR", "http", e);
      g_lastHttpError = e;
      return -1;
     }
   g_lastHttpError = "";
   response = CharArrayToString(result, 0, WHOLE_ARRAY, CP_UTF8);
   return code;
  }

void QueueReport(string json)
  {
   int n = ArraySize(g_pendingReports);
   ArrayResize(g_pendingReports, n + 1);
   g_pendingReports[n] = json;
   int h = FileOpen("ForexAITrader\\execution_reports.jsonl", FILE_READ | FILE_WRITE | FILE_TXT | FileScope() | FILE_ANSI);
   if(h != INVALID_HANDLE)
     {
      FileSeek(h, 0, SEEK_END);
      FileWriteString(h, json + "\n");
      FileClose(h);
     }
   FlushReports();
  }
void FlushReports()
  {
   string keep[];
   for(int i = 0; i < ArraySize(g_pendingReports); i++)
     {
      string resp;
      int code = Http("POST", "/execution-report", g_pendingReports[i], resp);
      if(code < 200 || code >= 300)
        {
         int n = ArraySize(keep);
         ArrayResize(keep, n + 1);
         keep[n] = g_pendingReports[i];
        }
     }
   ArrayResize(g_pendingReports, ArraySize(keep));
   for(int j = 0; j < ArraySize(keep); j++)
      g_pendingReports[j] = keep[j];
  }

void Report(string signalId, string phase, string status, uint retcode, ulong ticket, long positionId,
            string side, double volume, double price, double sl, double tp, double profit, string message)
  {
   int dg = (int)SymbolInfoInteger(g_ctx, SYMBOL_DIGITS);
   string rid = signalId + "-" + phase;
   if(status != "OK")
      rid += "-" + status + "-" + IntegerToString((long)TimeGMT()) + "-" + IntegerToString(GetTickCount() % 100000);
   string j = "{" + JS("report_id", rid) + "," + JS("signal_id", signalId) + "," +
              JS("phase", phase) + "," + JS("status", status) + "," + JI("retcode", retcode) + "," +
              JI("ticket", (long)ticket) + "," + JI("position_id", positionId) + "," + JS("symbol", g_ctx) + "," +
              JS("side", side) + "," + JD("volume", volume, 2) + "," + JD("price", price, dg) + "," +
              JD("sl", sl, dg) + "," + JD("tp", tp, dg) + "," + JD("profit", profit, 2) + "," +
              JS("message", message) + "," + JS("server_time", IsoUtc(TimeGMT())) + "}";
   LogEvent(status == "OK" ? "INFO" : "WARN", "execution_" + phase, j);
   QueueReport(j);
  }

//+------------------------------------------------------------------+
//| Market helpers                                                   |
//+------------------------------------------------------------------+
bool IsMarketOpen(string sym)
  {
   if(SymbolInfoInteger(sym, SYMBOL_TRADE_MODE) != SYMBOL_TRADE_MODE_FULL)
      return false;
   datetime now = TimeTradeServer();
   MqlDateTime dt;
   TimeToStruct(now, dt);
   long secs = dt.hour * 3600 + dt.min * 60 + dt.sec;
   datetime from, to;
   bool inSession = false;
   for(uint i = 0; i < 10; i++)
     {
      if(!SymbolInfoSessionTrade(sym, (ENUM_DAY_OF_WEEK)dt.day_of_week, i, from, to))
         break;
      if(secs >= (long)from && secs < (long)to)
        {
         inSession = true;
         break;
        }
     }
   if(!inSession)
      return false;
   MqlTick tick;
   if(!SymbolInfoTick(sym, tick))
      return false;
   return (now - tick.time) <= InpMaxTickAgeSeconds;
  }

int OwnPositions()
  {
   int n = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t > 0 && PositionGetInteger(POSITION_MAGIC) == InpMagic)
         n++;
     }
   return n;
  }

ulong FindOwnPosition(long positionId, string comment)
  {
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagic)
         continue;
      if((positionId > 0 && PositionGetInteger(POSITION_IDENTIFIER) == positionId) ||
         (StringLen(comment) > 0 && PositionGetString(POSITION_COMMENT) == comment))
         return t;
     }
   return 0;
  }

double VolumeForRisk(string sym, int slPoints, string &why)
  {
   double eq      = AccountInfoDouble(ACCOUNT_EQUITY);
   double point   = SymbolInfoDouble(sym, SYMBOL_POINT);
   double tSize   = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE);
   double tValue  = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE_LOSS);
   if(tValue <= 0)
      tValue = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE);
   double vMin = SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN);
   double vMax = SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX);
   double vStep = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
   if(eq <= 0 || point <= 0 || tSize <= 0 || tValue <= 0 || vStep <= 0 || slPoints <= 0)
     {
      why = "invalid sizing inputs";
      return 0.0;
     }
   double riskMoney = eq * EffRisk() / 100.0;
   double lossPerLot = (slPoints * point / tSize) * tValue;
   double raw = riskMoney / lossPerLot;
   double vol = MathFloor(raw / vStep + 1e-9) * vStep;
   vol = MathMin(vol, vMax);
   if(vol < vMin - 1e-12)
     {
      why = "minimum volume " + DoubleToString(vMin, 2) + " exceeds risk budget (max " + DoubleToString(raw, 4) + " lots)";
      return 0.0;
     }
   int stepDigits = (int)MathMax(0, MathCeil(-MathLog10(vStep) - 1e-9));
   return NormalizeDouble(vol, stepDigits);
  }

//+------------------------------------------------------------------+
//| Pre-trade checks: every check must pass                          |
//+------------------------------------------------------------------+
bool PreTradeChecks(string action, int slPoints, int tpPoints, double &volume, string &why)
  {
   volume = 0.0;
   if(!IsDemo())                                              { why = "account is not a verified DEMO account"; return false; }
   if(KillSwitchActive())                                     { why = "kill switch active"; return false; }
   if(!TerminalInfoInteger(TERMINAL_CONNECTED))               { why = "terminal not connected"; return false; }
   if(!TerminalInfoInteger(TERMINAL_TRADE_ALLOWED))           { why = "AutoTrading disabled in terminal"; return false; }
   if(!MQLInfoInteger(MQL_TRADE_ALLOWED))                     { why = "EA live trading not allowed"; return false; }
   if(!AccountInfoInteger(ACCOUNT_TRADE_ALLOWED))             { why = "account trading not allowed"; return false; }
   if(!AccountInfoInteger(ACCOUNT_TRADE_EXPERT))              { why = "expert trading not allowed for account"; return false; }
   if(action != "BUY" && action != "SELL")                    { why = "unsupported action " + action; return false; }
   if(!IsMarketOpen(g_ctx))                                   { why = "market closed or no fresh ticks"; return false; }
   int spread = (int)SymbolInfoInteger(g_ctx, SYMBOL_SPREAD);
   if(spread > EffMaxSpread())                                { why = "spread " + IntegerToString(spread) + " too high"; return false; }
   if(slPoints < InpMinSlPoints || slPoints > InpMaxSlPoints) { why = "stop loss distance out of bounds"; return false; }
   if(tpPoints <= 0)                                          { why = "take profit required"; return false; }
   int stopsLevel = (int)SymbolInfoInteger(g_ctx, SYMBOL_TRADE_STOPS_LEVEL);
   if(slPoints <= stopsLevel || tpPoints <= stopsLevel)       { why = "SL/TP inside broker stops level"; return false; }
   double dl, dd;
   UpdateRiskState(dl, dd);
   if(dl >= EffDailyLoss())                                   { why = "daily loss limit reached"; return false; }
   if(dd >= EffDrawdown())                                    { why = "total drawdown limit reached"; return false; }
   if(OwnPositions() >= EffMaxPos())                          { why = "max open positions reached"; return false; }
   if(AccountInfoInteger(ACCOUNT_MARGIN_MODE) != ACCOUNT_MARGIN_MODE_RETAIL_HEDGING && PositionSelect(g_ctx))
                                                              { why = "netting account with existing position on symbol"; return false; }
   volume = VolumeForRisk(g_ctx, slPoints, why);
   if(volume <= 0)
      return false;
   MqlTick tick;
   if(!SymbolInfoTick(g_ctx, tick))                           { why = "no tick"; return false; }
   double margin = 0.0;
   ENUM_ORDER_TYPE ot = action == "BUY" ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
   if(!OrderCalcMargin(ot, g_ctx, volume, action == "BUY" ? tick.ask : tick.bid, margin))
                                                              { why = "margin calculation failed"; return false; }
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   double freeAfter = AccountInfoDouble(ACCOUNT_MARGIN_FREE) - margin;
   if(freeAfter < eq * InpMinFreeMarginPercent / 100.0)       { why = "insufficient free margin"; return false; }
   return true;
  }

//+------------------------------------------------------------------+
//| Order lifecycle                                                  |
//+------------------------------------------------------------------+
// Close and verify the position is gone. Latches the kill switch if it cannot be closed.
bool CloseVerified(ulong ticket)
  {
   if(PositionSelectByTicket(ticket))
      g_trade.SetTypeFillingBySymbol(PositionGetString(POSITION_SYMBOL));
   ForgetWatched(ticket);
   g_trade.PositionClose(ticket, InpDeviationPoints);
   for(int i = 0; i < 20; i++)
     {
      if(!PositionSelectByTicket(ticket))
         return true;
      Sleep(250);
     }
   GlobalVariableSet("FAT_KILL", 1.0);
   GlobalVariablesFlush();
   LogEvent("CRITICAL", "close_failed", "could not close position " + IntegerToString((long)ticket) + "; kill switch FAT_KILL latched");
   return false;
  }

bool OpenPosition(string signalId, string action, int slPoints, int tpPoints, double volume, string comment, ulong &posTicket)
  {
   posTicket = 0;
   g_trade.SetTypeFillingBySymbol(g_ctx);
   MqlTick tick;
   SymbolInfoTick(g_ctx, tick);
   double point = SymbolInfoDouble(g_ctx, SYMBOL_POINT);
   int dg = (int)SymbolInfoInteger(g_ctx, SYMBOL_DIGITS);
   bool buy = action == "BUY";
   double price = buy ? tick.ask : tick.bid;
   double sl = NormalizeDouble(buy ? price - slPoints * point : price + slPoints * point, dg);
   double tp = NormalizeDouble(buy ? price + tpPoints * point : price - tpPoints * point, dg);
   bool sent = buy ? g_trade.Buy(volume, g_ctx, price, sl, tp, comment) : g_trade.Sell(volume, g_ctx, price, sl, tp, comment);
   uint rc = g_trade.ResultRetcode();
   ulong order = g_trade.ResultOrder();
   // Never assume failure on an ambiguous response: reconcile with broker state first.
   for(int i = 0; i < 20 && posTicket == 0; i++)
     {
      posTicket = FindOwnPosition((long)order, comment);
      if(posTicket == 0)
         Sleep(250);
     }
   if(posTicket == 0)
     {
      Report(signalId, "OPEN", "FAILED", rc, order, 0, action, volume, price, sl, tp, 0,
             "order not confirmed: " + g_trade.ResultRetcodeDescription() + (sent ? "" : " (send returned false)"));
      return false;
     }
   PositionSelectByTicket(posTicket);
   double aSl = PositionGetDouble(POSITION_SL);
   double aTp = PositionGetDouble(POSITION_TP);
   double aPrice = PositionGetDouble(POSITION_PRICE_OPEN);
   double aVol = PositionGetDouble(POSITION_VOLUME);
   long posId = PositionGetInteger(POSITION_IDENTIFIER);
   if(aSl <= 0 || aTp <= 0)
     {
      // Protection missing: restore it immediately or close the position.
      if(!g_trade.PositionModify(posTicket, sl, tp))
        {
         bool c = CloseVerified(posTicket);
         Report(signalId, "OPEN", "FAILED", rc, order, posId, action, aVol, aPrice, aSl, aTp, 0,
                c ? "position opened without protection and could not be protected; closed"
                  : "position opened without protection; protection AND close failed; kill switch latched");
         return false;
        }
      PositionSelectByTicket(posTicket);
      aSl = PositionGetDouble(POSITION_SL);
      aTp = PositionGetDouble(POSITION_TP);
     }
   Report(signalId, "OPEN", "OK", rc, order, posId, action, aVol, aPrice, aSl, aTp, 0,
          "opened; server-side SL/TP verified; requested_volume=" + DoubleToString(volume, 2));
   return true;
  }

bool ClosePosition(string signalId, ulong posTicket, string side)
  {
   if(!PositionSelectByTicket(posTicket))
     {
      Report(signalId, "CLOSE", "FAILED", 0, posTicket, 0, side, 0, 0, 0, 0, 0, "position not found before close");
      return false;
     }
   long posId = PositionGetInteger(POSITION_IDENTIFIER);
   double vol = PositionGetDouble(POSITION_VOLUME);
   g_trade.SetTypeFillingBySymbol(PositionGetString(POSITION_SYMBOL));
   ForgetWatched(posTicket);   // this close is reported here; the broker-close watcher must not report it again
   g_trade.PositionClose(posTicket, InpDeviationPoints);
   uint rc = g_trade.ResultRetcode();
   bool closed = false;
   for(int i = 0; i < 20 && !closed; i++)
     {
      closed = !PositionSelectByTicket(posTicket);
      if(!closed)
         Sleep(250);
     }
   if(!closed)
     {
      Report(signalId, "CLOSE", "FAILED", rc, posTicket, posId, side, vol, 0, 0, 0, 0,
             "close not confirmed: " + g_trade.ResultRetcodeDescription());
      return false;
     }
   double price = 0, profit = 0;
   if(HistorySelectByPosition(posId))
     {
      for(int d = HistoryDealsTotal() - 1; d >= 0; d--)
        {
         ulong dt = HistoryDealGetTicket(d);
         profit += HistoryDealGetDouble(dt, DEAL_PROFIT) + HistoryDealGetDouble(dt, DEAL_SWAP) + HistoryDealGetDouble(dt, DEAL_COMMISSION);
         if(HistoryDealGetInteger(dt, DEAL_ENTRY) == DEAL_ENTRY_OUT && price == 0)
            price = HistoryDealGetDouble(dt, DEAL_PRICE);
        }
     }
   Report(signalId, "CLOSE", "OK", rc, posTicket, posId, side, vol, price, 0, 0, profit, "closed and verified absent from open positions");
   return true;
  }

// Close own smoke-test positions that outlived the hold (e.g. EA restarted during the hold).
datetime g_lastWatchdog = 0;
void SmokeWatchdog()
  {
   if(TimeGMT() - g_lastWatchdog < 60)
      return;
   g_lastWatchdog = TimeGMT();
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagic || PositionGetString(POSITION_SYMBOL) != g_sym)
         continue;
      string c = PositionGetString(POSITION_COMMENT);
      if(StringFind(c, "FAT-SMK-") != 0)
         continue;
      if(TimeTradeServer() - (datetime)PositionGetInteger(POSITION_TIME) < HARD_MAX_SMOKE_HOLD_SECONDS + 30)
         continue;
      string side = PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY ? "BUY" : "SELL";
      LogEvent("WARN", "smoke_watchdog", "closing stale smoke position " + IntegerToString((long)t));
      ClosePosition(StringSubstr(c, 8), t, side);
     }
  }

// Re-send the most recent execution reports after a restart (Python de-duplicates by report_id).
void ReplayReports()
  {
   int h = FileOpen("ForexAITrader\\execution_reports.jsonl", FILE_READ | FILE_TXT | FileScope() | FILE_ANSI);
   if(h == INVALID_HANDLE)
      return;
   string lines[];
   while(!FileIsEnding(h))
     {
      string l = FileReadString(h);
      if(StringLen(l) < 2)
         continue;
      int n = ArraySize(lines);
      ArrayResize(lines, n + 1);
      lines[n] = l;
     }
   FileClose(h);
   int start = MathMax(0, ArraySize(lines) - 50);
   for(int i = start; i < ArraySize(lines); i++)
     {
      int n = ArraySize(g_pendingReports);
      ArrayResize(g_pendingReports, n + 1);
      g_pendingReports[n] = lines[i];
     }
  }

void EnsureProtection()
  {
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagic)   // every own position, on any symbol
         continue;
      if(PositionGetDouble(POSITION_SL) > 0)
         continue;
      string psym = PositionGetString(POSITION_SYMBOL);
      double point = SymbolInfoDouble(psym, SYMBOL_POINT);
      int dg = (int)SymbolInfoInteger(psym, SYMBOL_DIGITS);
      bool buy = PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY;
      double op = PositionGetDouble(POSITION_PRICE_OPEN);
      double sl = NormalizeDouble(buy ? op - InpMaxSlPoints * point : op + InpMaxSlPoints * point, dg);
      double tp = PositionGetDouble(POSITION_TP);
      g_trade.SetTypeFillingBySymbol(psym);
      if(!g_trade.PositionModify(t, sl, tp))
        {
         LogEvent("CRITICAL", "protect", "unprotected own position " + IntegerToString((long)t) + " could not be protected; closing");
         CloseVerified(t);
        }
      else
         LogEvent("WARN", "protect", "restored stop loss on own position " + IntegerToString((long)t));
     }
  }

//+------------------------------------------------------------------+
//| JSON (flat objects only - the Python side guarantees this shape) |
//+------------------------------------------------------------------+
string JGet(const string obj, const string key)
  {
   string pat = "\"" + key + "\":";
   int p = StringFind(obj, pat);
   if(p < 0)
      return "";
   p += StringLen(pat);
   int n = StringLen(obj);
   while(p < n && StringGetCharacter(obj, p) == ' ')
      p++;
   if(p < n && StringGetCharacter(obj, p) == '"')
     {
      int e = StringFind(obj, "\"", p + 1);
      return e < 0 ? "" : StringSubstr(obj, p + 1, e - p - 1);
     }
   int e2 = p;
   while(e2 < n)
     {
      ushort c = StringGetCharacter(obj, e2);
      if(c == ',' || c == '}')
         break;
      e2++;
     }
   return StringSubstr(obj, p, e2 - p);
  }

bool InList(string list, string item)
  {
   string parts[];
   int n = StringSplit(list, ',', parts);
   for(int i = 0; i < n; i++)
     {
      StringTrimLeft(parts[i]);
      StringTrimRight(parts[i]);
      if(parts[i] == item)
         return true;
     }
   return false;
  }

// Smoke test: chart symbol only. Strategy orders and closes: symbols in InpTradeSymbols that the terminal knows.
bool TradeSymbolAllowed(string sym, string kind)
  {
   if(kind == "SMOKE_TEST")
      return sym == g_sym;
   return (sym == g_sym || InList(InpTradeSymbols, sym)) && SymbolSelect(sym, true);
  }

void ProcessSignal(const string obj)
  {
   string sym = JGet(obj, "symbol");
   g_ctx = StringLen(sym) > 0 ? sym : g_sym;
   ProcessSignalCore(obj);
   g_ctx = g_sym;
  }

void ProcessSignalCore(const string obj)
  {
   string id      = JGet(obj, "signal_id");
   string action  = JGet(obj, "action");
   string kind    = JGet(obj, "kind");
   string sym     = JGet(obj, "symbol");
   string comment = JGet(obj, "comment");
   int    slp     = (int)StringToInteger(JGet(obj, "sl_points"));
   int    tpp     = (int)StringToInteger(JGet(obj, "tp_points"));
   int    hold    = (int)StringToInteger(JGet(obj, "hold_seconds"));
   long   expires = StringToInteger(JGet(obj, "expires_ts"));
   if(StringLen(id) == 0 || IsProcessed(id))
      return;
   MarkProcessed(id);   // at-most-once: persisted BEFORE any order is sent
   if(!TradeSymbolAllowed(sym, kind))                { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "symbol not allowed for " + kind); return; }
   if((long)TimeGMT() > expires)                     { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "signal expired"); return; }
   if((long)TimeGMT() > expires - 5)                 { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "signal too close to expiry"); return; }
   if(kind == "CLOSE")   // closing an own position only reduces risk: allowed even when strategy entries are off
     {
      string target = JGet(obj, "target");
      ulong ct = StringLen(target) > 0 ? FindOwnPosition(0, target) : 0;
      if(ct == 0)                                    { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "close target not found (already closed?)"); return; }
      if(PositionGetString(POSITION_SYMBOL) != sym)  { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "close target symbol mismatch"); return; }
      ClosePosition(id, ct, PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY ? "BUY" : "SELL");
      return;
     }
   if(kind == "SMOKE_TEST" && SmokeDone())           { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "smoke test already done for this login (EA latch)"); return; }
   if(kind == "SMOKE_TEST" && !InpAllowSmokeTest)    { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "smoke test not allowed by EA"); return; }
   if(kind == "STRATEGY" && !InpAllowStrategyTrading){ Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "strategy trading not allowed by EA"); return; }
   if(kind != "SMOKE_TEST" && kind != "STRATEGY")    { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "unknown signal kind"); return; }
   if(FindOwnPosition(0, comment) > 0)               { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "duplicate: position already exists"); return; }
   double vol;
   string why;
   if(!PreTradeChecks(action, slp, tpp, vol, why))
     {
      Report(id, "REJECT", "REJECTED", 0, 0, 0, action, vol, 0, 0, 0, 0, why);
      return;
     }
   ulong pos;
   if(kind == "SMOKE_TEST")
      LatchSmokeDone();   // latched before sending: at most one smoke order per login, even on ambiguous results
   if(!OpenPosition(id, action, slp, tpp, vol, comment, pos))
      return;
   if(kind == "SMOKE_TEST")
     {
      Sleep(1000 * (int)MathMax(1, MathMin(hold, HARD_MAX_SMOKE_HOLD_SECONDS)));
      ClosePosition(id, pos, action);
     }
  }

void PollSignals()
  {
   PollSignalsFor(g_sym);
   string parts[];
   int n = StringSplit(InpTradeSymbols, ',', parts);
   for(int i = 0; i < n; i++)
     {
      StringTrimLeft(parts[i]);
      StringTrimRight(parts[i]);
      if(StringLen(parts[i]) > 0 && parts[i] != g_sym)
         PollSignalsFor(parts[i]);
     }
  }

void PollSignalsFor(string sym)
  {
   string resp;
   int code = Http("GET", "/signals?symbol=" + sym, "", resp);
   if(code != 200)
      return;
   int a = StringFind(resp, "\"signals\":[");
   if(a < 0)
      return;
   a += StringLen("\"signals\":[");
   int b = StringFind(resp, "]", a);
   if(b < 0)
      return;
   string arr = StringSubstr(resp, a, b - a);
   int p = 0;
   while(true)
     {
      int s = StringFind(arr, "{", p);
      if(s < 0)
         break;
      int e = StringFind(arr, "}", s);
      if(e < 0)
         break;
      ProcessSignal(StringSubstr(arr, s, e - s + 1));
      p = e + 1;
     }
  }

// Own positions that disappeared since the last tick (server-side SL/TP, stop-out, manual close) are reported as
// CLOSE with the realized result under the opening signal id. Closes the EA performs itself are reported where they
// happen and removed from the watch list first (ForgetWatched), so they are not reported twice.
void ForgetWatched(ulong ticket)
  {
   for(int i = 0; i < ArraySize(g_wTickets); i++)
      if(g_wTickets[i] == ticket)
         g_wComments[i] = "";   // no FAT- prefix -> skipped by WatchOwnPositions
  }

void WatchOwnPositions()
  {
   ulong t2[];
   long p2[];
   string c2[], s2[], d2[];
   double v2[];
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagic)
         continue;
      int n = ArraySize(t2);
      ArrayResize(t2, n + 1); ArrayResize(p2, n + 1); ArrayResize(c2, n + 1);
      ArrayResize(s2, n + 1); ArrayResize(d2, n + 1); ArrayResize(v2, n + 1);
      t2[n] = t;
      p2[n] = PositionGetInteger(POSITION_IDENTIFIER);
      c2[n] = PositionGetString(POSITION_COMMENT);
      s2[n] = PositionGetString(POSITION_SYMBOL);
      d2[n] = PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY ? "BUY" : "SELL";
      v2[n] = PositionGetDouble(POSITION_VOLUME);
     }
   if(g_wInit)
     {
      for(int i = 0; i < ArraySize(g_wTickets); i++)
        {
         bool still = false;
         for(int k = 0; k < ArraySize(t2) && !still; k++)
            still = t2[k] == g_wTickets[i];
         string c = g_wComments[i];
         if(still || (StringFind(c, "FAT-STR-") != 0 && StringFind(c, "FAT-SMK-") != 0))
            continue;
         double price = 0, profit = 0;
         string why = "closed at broker";
         if(HistorySelectByPosition(g_wPosIds[i]))
           {
            for(int d = HistoryDealsTotal() - 1; d >= 0; d--)
              {
               ulong dt = HistoryDealGetTicket(d);
               profit += HistoryDealGetDouble(dt, DEAL_PROFIT) + HistoryDealGetDouble(dt, DEAL_SWAP) + HistoryDealGetDouble(dt, DEAL_COMMISSION);
               if(HistoryDealGetInteger(dt, DEAL_ENTRY) == DEAL_ENTRY_OUT && price == 0)
                 {
                  price = HistoryDealGetDouble(dt, DEAL_PRICE);
                  long r = HistoryDealGetInteger(dt, DEAL_REASON);
                  why = r == DEAL_REASON_SL ? "SL hit at broker" : r == DEAL_REASON_TP ? "TP hit at broker" :
                        r == DEAL_REASON_SO ? "stop out" : r == DEAL_REASON_EXPERT ? "closed by EA" : "closed manually/other";
                 }
              }
           }
         g_ctx = g_wSyms[i];
         Report(StringSubstr(c, 8), "CLOSE", "OK", 0, g_wTickets[i], g_wPosIds[i], g_wSides[i], g_wVols[i], price, 0, 0, profit, why);
         g_ctx = g_sym;
        }
     }
   ArrayCopy(g_wTickets, t2); ArrayResize(g_wTickets, ArraySize(t2));
   ArrayCopy(g_wPosIds, p2);  ArrayResize(g_wPosIds, ArraySize(p2));
   ArrayCopy(g_wComments, c2); ArrayResize(g_wComments, ArraySize(c2));
   ArrayCopy(g_wSyms, s2);    ArrayResize(g_wSyms, ArraySize(s2));
   ArrayCopy(g_wSides, d2);   ArrayResize(g_wSides, ArraySize(d2));
   ArrayCopy(g_wVols, v2);    ArrayResize(g_wVols, ArraySize(v2));
   g_wInit = true;
  }

//+------------------------------------------------------------------+
//| Outbound state                                                   |
//+------------------------------------------------------------------+
void SendHeartbeat()
  {
   string j = "{" + JS("ea_id", "ForexAITrader-" + EA_VERSION) + "," + JS("server_time", IsoUtc(TimeGMT())) + "," +
              JI("terminal_build", TerminalInfoInteger(TERMINAL_BUILD)) + "," +
              JB("connected", TerminalInfoInteger(TERMINAL_CONNECTED) != 0) + "," +
              JB("logged_in", AccountInfoInteger(ACCOUNT_LOGIN) > 0) + "," +
              JB("terminal_trade_allowed", TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) != 0) + "," +
              JB("mql_trade_allowed", MQLInfoInteger(MQL_TRADE_ALLOWED) != 0) + "," +
              JS("status", KillSwitchActive() ? "KILL_SWITCH" : "RUNNING") + "}";
   string r;
   Http("POST", "/heartbeat", j, r);
  }

void SendAccountState()
  {
   if(AccountInfoInteger(ACCOUNT_LOGIN) <= 0)
      return;
   double dl, dd;
   UpdateRiskState(dl, dd);
   string pos = "";
   for(int i = 0; i < PositionsTotal(); i++)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0)
         continue;
      int dg = (int)SymbolInfoInteger(PositionGetString(POSITION_SYMBOL), SYMBOL_DIGITS);
      if(StringLen(pos) > 0)
         pos += ",";
      pos += "{" + JI("ticket", (long)t) + "," + JS("symbol", PositionGetString(POSITION_SYMBOL)) + "," +
             JS("side", PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY ? "BUY" : "SELL") + "," +
             JD("volume", PositionGetDouble(POSITION_VOLUME), 2) + "," + JD("price_open", PositionGetDouble(POSITION_PRICE_OPEN), dg) + "," +
             JD("sl", PositionGetDouble(POSITION_SL), dg) + "," + JD("tp", PositionGetDouble(POSITION_TP), dg) + "," +
             JD("profit", PositionGetDouble(POSITION_PROFIT), 2) + "," + JI("magic", PositionGetInteger(POSITION_MAGIC)) + "," +
             JS("comment", PositionGetString(POSITION_COMMENT)) + "," +
             JS("time", IsoUtc(ToUtc((datetime)PositionGetInteger(POSITION_TIME)))) + "}";
     }
   string j = "{" + JS("ea_id", "ForexAITrader-" + EA_VERSION) + "," + JI("login", AccountInfoInteger(ACCOUNT_LOGIN)) + "," +
              JS("server", AccountInfoString(ACCOUNT_SERVER)) + "," + JS("company", AccountInfoString(ACCOUNT_COMPANY)) + "," +
              JS("currency", AccountInfoString(ACCOUNT_CURRENCY)) + "," + JS("trade_mode", TradeModeStr()) + "," +
              JI("leverage", AccountInfoInteger(ACCOUNT_LEVERAGE)) + "," + JD("balance", AccountInfoDouble(ACCOUNT_BALANCE), 2) + "," +
              JD("equity", AccountInfoDouble(ACCOUNT_EQUITY), 2) + "," + JD("margin", AccountInfoDouble(ACCOUNT_MARGIN), 2) + "," +
              JD("margin_free", AccountInfoDouble(ACCOUNT_MARGIN_FREE), 2) + "," +
              JB("trade_allowed", AccountInfoInteger(ACCOUNT_TRADE_ALLOWED) != 0 && TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) != 0) + "," +
              JB("ea_trading_enabled", MQLInfoInteger(MQL_TRADE_ALLOWED) != 0) + "," + JB("kill_switch", KillSwitchActive()) + "," +
              JD("daily_loss_percent", dl, 4) + "," + JD("drawdown_percent", dd, 4) + "," + "\"positions\":[" + pos + "]}";
   string r;
   Http("POST", "/account-state", j, r);
  }

int SendMarketDataFor(string sym, ENUM_TIMEFRAMES tf, string tfName, bool withBars)
  {
   MqlTick tick;
   if(!SymbolInfoTick(sym, tick) || tick.bid <= 0)
      return -1;
   int dg = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
   double tv = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE);
   string bars = "";
   if(withBars)
     {
      MqlRates rates[];
      ArraySetAsSeries(rates, false);
      int n = CopyRates(sym, tf, 1, InpBarsToSend, rates);   // closed bars only, oldest first
      if(n <= 0)
         return -1;
      for(int i = 0; i < n; i++)
        {
         if(i > 0)
            bars += ",";
         bars += "{" + JS("t", IsoUtc(ToUtc(rates[i].time))) + "," + JD("o", rates[i].open, dg) + "," + JD("h", rates[i].high, dg) + "," +
                 JD("l", rates[i].low, dg) + "," + JD("c", rates[i].close, dg) + "," + JI("tv", rates[i].tick_volume) + "," +
                 JI("sp", rates[i].spread) + "}";
        }
     }
   string j = "{" + JS("ea_id", "ForexAITrader-" + EA_VERSION) + "," + JS("symbol", sym) + "," +
              JS("timeframe", tfName) + "," + JS("server_time", IsoUtc(TimeGMT())) + "," +
              JS("tick_time", IsoUtc(ToUtc(tick.time))) + "," + JD("bid", tick.bid, dg) + "," + JD("ask", tick.ask, dg) + "," +
              JD("point", SymbolInfoDouble(sym, SYMBOL_POINT), 10) + "," + JI("digits", dg) + "," +
              JI("spread_points", SymbolInfoInteger(sym, SYMBOL_SPREAD)) + "," +
              JD("tick_size", SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE), 10) + "," + JD("tick_value", tv > 0 ? tv : 1e-9, 10) + "," +
              JD("volume_min", SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN), 4) + "," + JD("volume_max", SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX), 4) + "," +
              JD("volume_step", SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP), 4) + "," + JB("market_open", IsMarketOpen(sym)) + "," +
              JB("trade_allowed", SymbolInfoInteger(sym, SYMBOL_TRADE_MODE) == SYMBOL_TRADE_MODE_FULL) + "," +
              "\"bars\":[" + bars + "]}";
   string r;
   return Http("POST", "/market-data", j, r);
  }

int StreamIndex(string key)
  {
   for(int i = 0; i < ArraySize(g_streamKeys); i++)
      if(g_streamKeys[i] == key)
         return i;
   int n = ArraySize(g_streamKeys);
   ArrayResize(g_streamKeys, n + 1);
   ArrayResize(g_streamLast, n + 1);
   g_streamKeys[n] = key;
   g_streamLast[n] = 0;
   return n;
  }

// One tick message per symbol per timer cycle; on a newly closed bar the message for that timeframe carries bars.
void SendMarketData()
  {
   string syms[], tfs[];
   int ns = StringSplit(InpStreamSymbols, ',', syms);
   int nt = StringSplit(InpStreamTimeframes, ',', tfs);
   if(nt <= 0)
     {
      ArrayResize(tfs, 1);
      tfs[0] = StringSubstr(EnumToString(InpTimeframe), 7);
      nt = 1;
     }
   bool chartIncluded = false;
   for(int i = 0; i <= ns; i++)
     {
      string sym = i < ns ? syms[i] : g_sym;   // the chart symbol is always streamed (smoke test / risk checks)
      StringTrimLeft(sym);
      StringTrimRight(sym);
      if(i < ns && sym == g_sym)
         chartIncluded = true;
      if(i == ns && chartIncluded)
         break;
      if(sym == "" || !SymbolSelect(sym, true))
         continue;
      bool sent = false;
      for(int k = 0; k < nt; k++)
        {
         string tfName = tfs[k];
         StringTrimLeft(tfName);
         StringTrimRight(tfName);
         ENUM_TIMEFRAMES tf = TfFromString(tfName);
         if(tf == PERIOD_CURRENT)
            continue;
         int idx = StreamIndex(sym + "|" + tfName);
         datetime lastClosed = iTime(sym, tf, 1);
         if(lastClosed > 0 && lastClosed != g_streamLast[idx])
           {
            if(SendMarketDataFor(sym, tf, tfName, true) == 200)
               g_streamLast[idx] = lastClosed;
            sent = true;
           }
        }
      if(!sent)
        {
         string tf0 = tfs[0];
         StringTrimLeft(tf0);
         StringTrimRight(tf0);
         SendMarketDataFor(sym, TfFromString(tf0), tf0, false);
        }
     }
  }

//+------------------------------------------------------------------+
//| Economic calendar export (MT5 built-in calendar, read-only)      |
//+------------------------------------------------------------------+
string CalNum(bool has, double v) { return has ? DoubleToString(v, 6) : ""; }

string CalClean(string x)
  {
   StringReplace(x, "\t", " ");
   StringReplace(x, "\n", " ");
   StringReplace(x, "\r", " ");
   return x;
  }

// Writes moderate/high importance events of one currency (or all configured ones) into a TSV file atomically.
int ExportCalendar(string fileBase, datetime from, datetime to, string currencies)
  {
   string curs[];
   int nc = StringSplit(currencies, ',', curs);
   int h = FileOpen(fileBase + ".tmp", FILE_WRITE | FILE_TXT | FILE_COMMON | FILE_ANSI);
   if(h == INVALID_HANDLE)
      return -1;
   FileWriteString(h, "value_id\tevent_id\ttime_server\tcurrency\timportance\ttime_mode\tname\tactual\tforecast\tprevious\trevised_previous\tunit\tmultiplier\n");
   int rows = 0;
   bool failed = false;
   for(int c = 0; c < nc; c++)
     {
      string cur = curs[c];
      StringTrimLeft(cur);
      StringTrimRight(cur);
      MqlCalendarValue vals[];
      ResetLastError();
      int n = CalendarValueHistory(vals, from, to, NULL, cur);
      if(n < 0 || (n == 0 && GetLastError() != 0))
        {
         failed = true;
         continue;
        }
      string chunk = "";
      for(int i = 0; i < n; i++)
        {
         MqlCalendarEvent ev;
         if(!CalendarEventById(vals[i].event_id, ev) || ev.importance < CALENDAR_IMPORTANCE_MODERATE)
            continue;
         chunk += IntegerToString((long)vals[i].id) + "\t" + IntegerToString((long)vals[i].event_id) + "\t" +
                  IntegerToString((long)vals[i].time) + "\t" + cur + "\t" + IntegerToString((int)ev.importance) + "\t" +
                  IntegerToString((int)ev.time_mode) + "\t" + CalClean(ev.name) + "\t" +
                  CalNum(vals[i].HasActualValue(), vals[i].GetActualValue()) + "\t" +
                  CalNum(vals[i].HasForecastValue(), vals[i].GetForecastValue()) + "\t" +
                  CalNum(vals[i].HasPreviousValue(), vals[i].GetPreviousValue()) + "\t" +
                  CalNum(vals[i].HasRevisedValue(), vals[i].GetRevisedValue()) + "\t" +
                  IntegerToString((int)ev.unit) + "\t" + IntegerToString((int)ev.multiplier) + "\n";
         rows++;
         if(StringLen(chunk) > 60000)
           {
            FileWriteString(h, chunk);
            chunk = "";
           }
        }
      FileWriteString(h, chunk);
     }
   FileClose(h);
   if(failed)   // never publish a partial export: a missing currency must make the calendar go stale
     {
      FileDelete(fileBase + ".tmp", FILE_COMMON);
      return -1;
     }
   if(!FileMove(fileBase + ".tmp", FILE_COMMON, fileBase + ".tsv", FILE_COMMON | FILE_REWRITE))
      return -1;
   return rows;
  }

// History once per EA start (one currency per timer tick), then the recent window every InpCalendarEveryMinutes.
void CalendarStep()
  {
   if(InpCalendarEveryMinutes <= 0)
      return;
   datetime now = TimeGMT();
   if(!g_calHistDone && now - g_initTime >= 20)
     {
      if(g_calNext < 0)
        {
         StringSplit(InpCalendarCurrencies, ',', g_calJobs);
         g_calNext = 0;
        }
      if(g_calNext < ArraySize(g_calJobs))
        {
         string cur = g_calJobs[g_calNext];
         StringTrimLeft(cur);
         StringTrimRight(cur);
         datetime to = TimeTradeServer();
         int rows = ExportCalendar("ForexAITrader\\calendar\\hist_" + cur, to - (datetime)((long)InpCalendarHistoryYears * 365 * 86400), to, cur);
         LogEvent(rows >= 0 ? "INFO" : "ERROR", "calendar", "history " + cur + ": " + IntegerToString(rows) + " events");
         g_calNext++;
         return;
        }
      g_calHistDone = true;
     }
   if(now - g_calLastRecent >= InpCalendarEveryMinutes * 60 && now - g_initTime >= 10)
     {
      datetime srv = TimeTradeServer();
      int rows = ExportCalendar("ForexAITrader\\calendar\\recent", srv - 2 * 86400, srv + 8 * 86400, InpCalendarCurrencies);
      if(rows < 0)
         LogEvent("ERROR", "calendar", "recent calendar export failed, error " + IntegerToString(GetLastError()));
      g_calLastRecent = now;
     }
  }

//+------------------------------------------------------------------+
//| Strategy Tester baseline (no WebRequest available in tester)     |
//+------------------------------------------------------------------+
void TesterTick()
  {
   datetime bt = iTime(g_sym, InpTimeframe, 0);
   if(bt == g_testerLastBar)
      return;
   g_testerLastBar = bt;
   double f[], s[];
   if(CopyBuffer(g_maFast, 0, 1, 2, f) != 2 || CopyBuffer(g_maSlow, 0, 1, 2, s) != 2)
      return;
   string action = "";
   if(f[0] <= s[0] && f[1] > s[1])
      action = "BUY";
   if(f[0] >= s[0] && f[1] < s[1])
      action = "SELL";
   if(action == "" || !InpAllowStrategyTrading)
      return;
   double vol;
   string why;
   string id = "T" + IntegerToString((long)bt);
   if(!PreTradeChecks(action, InpTesterSlPoints, InpTesterTpPoints, vol, why))
      return;
   ulong pos;
   OpenPosition(id, action, InpTesterSlPoints, InpTesterTpPoints, vol, "FAT-TST-" + IntegerToString((long)bt), pos);
  }

//+------------------------------------------------------------------+
//| Broker history export (read-only market data, no trading)        |
//+------------------------------------------------------------------+
ENUM_TIMEFRAMES TfFromString(string tf)
  {
   if(tf == "M1")  return PERIOD_M1;
   if(tf == "M5")  return PERIOD_M5;
   if(tf == "M15") return PERIOD_M15;
   if(tf == "M30") return PERIOD_M30;
   if(tf == "H1")  return PERIOD_H1;
   if(tf == "H4")  return PERIOD_H4;
   if(tf == "D1")  return PERIOD_D1;
   return PERIOD_CURRENT;
  }

// Returns 1 = exported, 0 = data not ready yet (retry later), -1 = skip (invalid job / write failure).
int ExportHistory(string sym, string tfName, bool lastAttempt)
  {
   ENUM_TIMEFRAMES tf = TfFromString(tfName);
   if(tf == PERIOD_CURRENT || !SymbolSelect(sym, true))
     {
      LogEvent("ERROR", "history", "unknown symbol or timeframe " + sym + " " + tfName);
      return -1;
     }
   if(!(bool)SeriesInfoInteger(sym, tf, SERIES_SYNCHRONIZED) && !lastAttempt)
     {
      datetime probe[];
      CopyTime(sym, tf, 0, 1, probe);   // triggers history download from the server
      return 0;
     }
   datetime to = TimeCurrent();
   datetime from = to - (datetime)((long)InpHistoryYears * 365 * 86400);
   MqlRates rates[];
   ArraySetAsSeries(rates, false);
   int n = CopyRates(sym, tf, from, to, rates);
   if(n <= 0)
      return lastAttempt ? -1 : 0;
   if(rates[n - 1].time == iTime(sym, tf, 0))   // drop the still-forming bar
      n--;
   int dg = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
   string base = "ForexAITrader\\history\\" + sym + "_" + tfName;
   int h = FileOpen(base + ".tmp", FILE_WRITE | FILE_TXT | FILE_COMMON | FILE_ANSI);
   if(h == INVALID_HANDLE)
     {
      LogEvent("ERROR", "history", "cannot write " + base + ".tmp, error " + IntegerToString(GetLastError()));
      return -1;
     }
   FileWriteString(h, "time_server,open,high,low,close,tick_volume,spread,real_volume\n");
   string chunk = "";
   for(int i = 0; i < n; i++)
     {
      chunk += IntegerToString((long)rates[i].time) + "," + DoubleToString(rates[i].open, dg) + "," + DoubleToString(rates[i].high, dg) + "," +
               DoubleToString(rates[i].low, dg) + "," + DoubleToString(rates[i].close, dg) + "," + IntegerToString(rates[i].tick_volume) + "," +
               IntegerToString(rates[i].spread) + "," + IntegerToString(rates[i].real_volume) + "\n";
      if(i % 2000 == 1999)
        {
         FileWriteString(h, chunk);
         chunk = "";
        }
     }
   FileWriteString(h, chunk);
   FileClose(h);
   if(!FileMove(base + ".tmp", FILE_COMMON, base + ".csv", FILE_COMMON | FILE_REWRITE))
     {
      LogEvent("ERROR", "history", "cannot move " + base + ".csv, error " + IntegerToString(GetLastError()));
      return -1;
     }
   // Metadata written after the CSV: the importer only converts a CSV whose meta is at least as new.
   int hm = FileOpen(base + ".meta.tmp", FILE_WRITE | FILE_TXT | FILE_COMMON | FILE_ANSI);
   if(hm != INVALID_HANDLE)
     {
      FileWriteString(hm, "{" + JS("symbol", sym) + "," + JS("timeframe", tfName) + "," + JI("rows", n) + "," + JI("digits", dg) + "," +
                      JI("server_offset_seconds", g_srvOffset) + "," + JS("exported_at", IsoUtc(TimeGMT())) + "," +
                      JS("server", AccountInfoString(ACCOUNT_SERVER)) + "," +
                      JI("terminal_max_bars", TerminalInfoInteger(TERMINAL_MAXBARS)) + "}");
      FileClose(hm);
      if(!FileMove(base + ".meta.tmp", FILE_COMMON, base + ".meta.json", FILE_COMMON | FILE_REWRITE))
         LogEvent("ERROR", "history", "cannot move " + base + ".meta.json, error " + IntegerToString(GetLastError()));
     }
   return 1;
  }

// Exports one dataset per timer tick so that the EA keeps serving the bridge in between.
void HistoryStep()
  {
   if(InpHistoryEveryHours <= 0)
      return;
   datetime now = TimeGMT();
   if(g_histNext < 0)
     {
      bool requested = FileIsExist("ForexAITrader\\history\\EXPORT_NOW", FILE_COMMON);
      bool due = g_histLastRun == 0 ? now - g_initTime >= 30 : now - g_histLastRun >= (datetime)InpHistoryEveryHours * 3600;
      if(!requested && !due)
         return;
      if(requested)
         FileDelete("ForexAITrader\\history\\EXPORT_NOW", FILE_COMMON);
      string syms[], tfs[];
      int ns = StringSplit(InpHistorySymbols, ',', syms), nt = StringSplit(InpHistoryTimeframes, ',', tfs);
      ArrayResize(g_histJobs, 0);
      for(int i = 0; i < ns; i++)
         for(int k = 0; k < nt; k++)
           {
            StringTrimLeft(syms[i]); StringTrimRight(syms[i]); StringTrimLeft(tfs[k]); StringTrimRight(tfs[k]);
            int m = ArraySize(g_histJobs);
            ArrayResize(g_histJobs, m + 1);
            g_histJobs[m] = syms[i] + "|" + tfs[k];
           }
      string xs[], xt[];
      int nxs = StringLen(InpHistoryExtraSymbols) > 0 ? StringSplit(InpHistoryExtraSymbols, ',', xs) : 0;
      int nxt = StringSplit(InpHistoryExtraTimeframes, ',', xt);
      for(int i = 0; i < nxs; i++)
         for(int k = 0; k < nxt; k++)
           {
            StringTrimLeft(xs[i]); StringTrimRight(xs[i]); StringTrimLeft(xt[k]); StringTrimRight(xt[k]);
            int m = ArraySize(g_histJobs);
            ArrayResize(g_histJobs, m + 1);
            g_histJobs[m] = xs[i] + "|" + xt[k];
           }
      g_histNext = 0;
      g_histAttempt = 0;
      g_histOk = 0;
      return;
     }
   if(g_histNext >= ArraySize(g_histJobs))
     {
      LogEvent("INFO", "history", "export finished: " + IntegerToString(g_histOk) + "/" + IntegerToString(ArraySize(g_histJobs)) + " datasets");
      g_histNext = -1;
      g_histLastRun = now;
      return;
     }
   string parts[];
   StringSplit(g_histJobs[g_histNext], '|', parts);
   int r = ExportHistory(parts[0], parts[1], g_histAttempt >= 29);
   if(r == 0)
     {
      g_histAttempt++;
      return;   // retry on the next timer tick (up to ~1 minute per dataset)
     }
   if(r == 1)
      g_histOk++;
   g_histNext++;
   g_histAttempt = 0;
  }

//+------------------------------------------------------------------+
//| Event handlers                                                   |
//+------------------------------------------------------------------+
int OnInit()
  {
   g_sym = _Symbol;
   g_ctx = g_sym;
   g_tester = MQLInfoInteger(MQL_TESTER) != 0;
   g_trade.SetExpertMagicNumber(InpMagic);
   g_trade.SetDeviationInPoints(InpDeviationPoints);
   g_trade.SetTypeFillingBySymbol(g_sym);
   g_trade.SetAsyncMode(false);
   UpdateServerOffset();
   if(g_tester)
     {
      g_maFast = iMA(g_sym, InpTimeframe, InpTesterFastMA, 0, MODE_SMA, PRICE_CLOSE);
      g_maSlow = iMA(g_sym, InpTimeframe, InpTesterSlowMA, 0, MODE_SMA, PRICE_CLOSE);
      if(g_maFast == INVALID_HANDLE || g_maSlow == INVALID_HANDLE)
         return INIT_FAILED;
      return INIT_SUCCEEDED;
     }
   if(StringLen(InpApiToken) < 16)
     {
      LogEvent("ERROR", "init", "InpApiToken missing; load the ForexAITrader.set preset");
      return INIT_PARAMETERS_INCORRECT;
     }
   g_initTime = TimeGMT();
   LoadProcessed();
   ReplayReports();
   EventSetTimer(MathMax(1, InpTimerSeconds));
   string acct = AccountInfoInteger(ACCOUNT_LOGIN) > 0 ? TradeModeStr() : "NOT_LOGGED_IN";
   LogEvent("INFO", "init", "EA " + EA_VERSION + " started on " + g_sym + ", account mode " + acct +
            (IsDemo() || AccountInfoInteger(ACCOUNT_LOGIN) <= 0 ? "" : " - TRADING BLOCKED (not demo)"));
   return INIT_SUCCEEDED;
  }

void OnDeinit(const int reason)
  {
   EventKillTimer();
   if(!g_tester)
      LogEvent("INFO", "deinit", "EA stopped, reason " + IntegerToString(reason));
  }

void OnTick()
  {
   if(g_tester)
      TesterTick();
  }

void OnTimer()
  {
   UpdateServerOffset();
   datetime now = TimeGMT();
   if(now - g_lastHeartbeat >= 10)
     {
      SendHeartbeat();
      g_lastHeartbeat = now;
     }
   if(now - g_lastAccount >= 4)
     {
      SendAccountState();
      g_lastAccount = now;
     }
   SendMarketData();
   FlushReports();
   if(IsDemo())
     {
      EnsureProtection();
      SmokeWatchdog();
      PollSignals();
      WatchOwnPositions();
     }
   HistoryStep();   // last: large exports must never delay protection or signal handling
   CalendarStep();
  }
//+------------------------------------------------------------------+
