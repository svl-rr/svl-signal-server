# SVL Signal Server TODO

## Phase 1: Core Correctness & Crash Fixes
- [x] `signal_config.py:35-36`: Guard `_DispatchSignalingMode` against missing/`None` `IMSVL_DISPATCH_SIGNALING` memory variable (`(context.memory_vars.get(...) or '').lower() == 'yes'`).
- [x] `signal_config.py:140, 153`: Fix `SingleHeadCPLMast.PutAspect` `is_flashing` check (`appearance.startswith('HEAD_FLASHING_')`) and add missing `@classmethod` on `GetAppearance`.
- [x] `signal_config.yaml:1056, 1067`: Fix indentation of `permissive: true` under `LoopInner` / `LoopOuter` in `mtmarvell_to_loop`.
- [x] `jmri.py:196`: Add `create_on_404=False` parameter to `FakeJMRI._PostToJMRI`.
- [x] `signal_server.py:551-553`: Replace `type=bool` with `action='store_true'` for `--fake_jmri`, `--pretty`, and `--output_xml`.
- [x] `signal_server.py:110`: Pass `encoding='unicode'` to `etree.tostring(...)` in `OutputXML()`.
- [x] `signal_config.py:444, 456, 517`: Fix `AttributeError` string formatting (`%` instead of `,`).
- [x] `signal_config.py:242`: Add default `jmri_for_mem=None` to `DoubleHeadTriLightMast.PutAspect`.
- [x] `signal_config.py:88-93`: Remove unreachable code in `HasRouteDispatchConfigs`.
- [x] `signal_server.py:511, 543-546`: Update or remove deprecated Selenium 3 `ScrapePanels` / `Scrape` code (`find_elements_by_tag_name`, missing `driver.quit()`).

## Phase 2: `OpenlcbLayoutHandle` Threading, Python 3 & Cache Fixes
- [x] `signal_server.py:122-171`: Initialize `self._rcv_data` before starting `_recv_thread`, fix `bytes`/`str` `TypeError`, detect socket EOF (`b''`) and reconnect, and explicitly close the old socket on re-init.
- [x] `signal_server.py:145-152, 316`: Stop holding `_s_lock` across blocking 1s `recv()` (use `select.select` outside the lock so `_Send()` isn't stalled).
- [x] `signal_server.py:167, 176, 184-245`: Fix CAN payload truncation (`packet[2:]` instead of `packet[2:-1]`), use bitwise operations on `int(header, 16)` instead of `bin()` string slicing, and hoist `mti_descriptions` to module scope.
- [x] `signal_server.py:283, 313, 326-329`: Separate tri-light and CPL lamp caches with thread-safe locking and update `_BroadcastCache` to rebroadcast both safely.
- [x] `signal_server.py:323`: Fix `logging.exception('Send to socket failed: %s', err)`.

## Phase 3: Performance Optimizations
- [ ] `jmri.py`: Cache last-sent values for `SetMemoryVar`, `SetTriLightSignalHeadAppearance`, and `SetSignalMastAspect` to skip unchanged HTTP POSTs; reuse persistent HTTP connections (`http.client.HTTPConnection`) with explicit timeouts.
- [ ] `signal_server.py:437` & `signal_config.py:469`: Cache parsed config by `(st_mtime, st_size)` so `signal_config.yaml` is only reloaded when modified; use `with open(...)` and `yaml.CSafeLoader` (with `yaml.SafeLoader` fallback).
- [ ] `signal_server.py:45-50` & `signal_config.py:99-122, 333`: Memoize `GetIntendedAspect` per `LayoutContext` (eliminating `O(N²)` re-evaluation) and add `in_progress` cycle detection.
- [ ] `signal_server.py:561-568` & `jmri.py:86`: Default log level to `INFO` with a `--debug` flag, use `RotatingFileHandler`, and remove `logging.debug(sensor_data_json)`.
- [ ] `signal_server.py:413-414, 478-488`: Pre-serialize `/status` JSON bytes once per `Update()`.

## Phase 4: Verification & Tests
- [ ] Add `unittest` suite covering config parsing, CPL flashing, dispatch mode fallback, memoization & cycle detection, OpenLCB frame parsing/caching, and `JMRI` write-caching / `FakeJMRI` smoke test.

## Open Questions
- [ ] `signal_requirements.py:26`: Confirm whether `SENSOR_UNKNOWN` returning `True` (satisfied) is intentional.
- [ ] `signal_server.py:504-546`: Confirm whether `ScrapePanels` / Selenium is still used or can be removed.
