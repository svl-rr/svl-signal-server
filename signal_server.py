import logging
import logging.handlers
import argparse
from enums import *
from signal_requirements import *
import signal_config
import jmri
import os
import traceback
import time
import prettytable
from lxml import etree
import socket
import select
from threading import Thread, RLock
from selenium import webdriver
import sys
import urllib.parse
import json

DIR = os.path.dirname(os.path.abspath(__file__))

SIGNAL_CONFIG_FILE = os.path.join(DIR, 'signal_config.yaml')
SVL_JMRI_SERVER_HOST = 'http://127.0.0.1:3000'
SECONDS_BETWEEN_POLLS = 1.5

# Caps the logs at 200 MB: the current file plus three rotated copies.
LOG_FILE_MAX_BYTES = 50 * 1024 * 1024
LOG_FILE_BACKUP_COUNT = 3

# This could be smarter if we listened to requests
# from freshly-booted nodes.
SECONDS_BETWEEN_FULL_LCC_CACHE_BROADCAST = None

# Nodes tend to boot in groups, so wait for this long after the last
# Initialization Complete and then rebroadcast the cache just once.
SECONDS_OF_QUIET_BEFORE_LCC_CACHE_BROADCAST = 5

SCRAPE_PANELS_ON_STARTUP = False

# Shared state for the optional HTTP status endpoint. Populated by Update(),
# read by the status server. Lock is mandatory: Update() runs in main thread,
# HTTP requests come in on the http.server thread.
_status_lock = RLock()
_status_state = {
    'masts': {},        # {mast_name: {type, aspect, appearance, upper, lower, lit, reason, ts}}
    'last_update_ts': None,
    'signaling_mode': None,  # 'block' or 'dispatch'
    'config_path': SIGNAL_CONFIG_FILE,
}

# TODO: JMRI handle should be passed in to SignalMast __init__.


class LayoutContext(object):
    def __init__(self, turnout_state, sensor_state, memory_vars, masts):
        self.turnout_state = turnout_state
        self.sensor_state = sensor_state
        self.memory_vars = memory_vars
        self.masts = masts

def _SignalHeadTree(address, name):
    CLASS = 'jmri.implementation.configurexml.DccSignalHeadXml'
    head = etree.Element('signalhead')
    head.attrib['class'] = CLASS

    system_name_text = 'NH$%s' % address
    head.attrib['systemName'] = system_name_text
    head.attrib['userName'] = name

    systemName = etree.Element('systemName')
    systemName.text = system_name_text
    head.append(systemName)

    userName = etree.Element('userName')
    userName.text = name
    head.append(userName)

    useAddressOffSet = etree.Element('useAddressOffSet')
    useAddressOffSet.text = 'no'
    head.append(useAddressOffSet)

    # Default NCE Light-It Aspect numbers.
    aspects = {
        'Red': 0,
        'Yellow': 1,
        'Green': 2,
        'Flashing Red': 3,
        'Flashing Yellow': 4,
        'Flashing Green': 5,

        # Not implemented.
        'Dark': 31,
        'Lunar': 31,
        'Flashing Lunar': 31,
    }

    for aspect_name, aspect_num in aspects.items():
        aspect = etree.Element('aspect', defines=aspect_name)
        number = etree.Element('number')
        number.text = str(aspect_num)
        aspect.append(number)
        head.append(aspect)

    return head


def OutputXML():
    signal_masts_by_name = signal_config.LoadConfig(SIGNAL_CONFIG_FILE)
    signalheads = etree.Element('signalheads')
    for name, mast in signal_masts_by_name.items():
        if type(mast) == signal_config.DoubleHeadTriLightMast:
            upper = _SignalHeadTree(mast._upper_head_address, mast._mast_name + '_upper')
            signalheads.append(upper)
            lower = _SignalHeadTree(mast._lower_head_address, mast._mast_name + '_lower')
            signalheads.append(lower)
        elif type(mast) == signal_config.SingleHeadTriLightMast:
            signalheads.append(_SignalHeadTree(mast._head_address, mast._mast_name))

    print(etree.tostring(signalheads, pretty_print=True, encoding='unicode'))


_MTI_DESCRIPTIONS = {
    0x100: 'Initialization Complete (Full)',
    0x101: 'Initialization Complete (Simple)',

    0x488: 'Verify NodeID (Addressed)',
    0x490: 'Verify NodeID (Global)',

    0x170: 'Verified NodeID (Full)',
    0x171: 'Verified NodeID (Simple)',

    0x068: 'Optional Interaction Rejected',

    0x0a8: 'Terminate due to Error',

    0x4a4: 'Consumer Range Identified',
    0x4c4: 'Consumer Identified and State=Valid',
    0x4c5: 'Consumer Identified and State=Invalid',
    0x4c7: 'Consumer Identified and State=Unknown',

    0x524: 'Producer Range Identified',
    0x544: 'Producer Identified and State=Valid',
    0x545: 'Producer Identified and State=Invalid',
    0x547: 'Producer Identified and State=Unknown',

    0x5b4: 'P/C Event Report',

    0x668: 'Protocol Support Reply',
    0x828: 'Protocol Support Inquiry',

    0x8f4: 'Identify Consumer',
    0x914: 'Identify Producer',

    0xa08: 'SNIP Reply',
    0xde8: 'SNIP Request',
}
_INIT_COMPLETE_MTIS = (0x100, 0x101)


class OpenlcbLayoutHandle(object):
    def __init__(self, openlcb_network):
        self._network = openlcb_network
        self._s_lock = RLock()
        self._cache_lock = RLock()
        self._s = None
        self._rcv_data = ''
        # {mast_name -> (first_eventid, appearance)}
        self._trilight_cache = {}
        # {lamp_first_eventid -> appearance}
        self._lamp_cache = {}
        self._last_broadcast_time = time.time()
        self._last_node_init_time = None
        self._InitSocket()
        self._recv_thread = Thread(target=self._CheckForIncomingLCCData)
        self._recv_thread.daemon = True
        self._recv_thread.start()

    def _InitSocket(self):
        logging.info('Initializing OpenLCB Hub socket')
        with self._s_lock:
            if self._s is not None:
                try:
                    self._s.close()
                except Exception:
                    pass
                self._s = None
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(1.0)
                s.connect(('localhost', 12021))
                self._s = s
            except Exception:
                logging.exception("Error initializing OLCB socket")

    def _RemoveJunk(self, eventid):
        return (eventid
                .replace(' ', '')
                .replace(':', '')
                .replace('.', ''))

    def _CheckForIncomingLCCData(self):
        while True:
            # Checked first: the idle-socket paths below `continue`.
            if (self._last_node_init_time is not None and
                    time.time() - self._last_node_init_time >= SECONDS_OF_QUIET_BEFORE_LCC_CACHE_BROADCAST):
                self._last_node_init_time = None
                self._last_broadcast_time = time.time()
                self._BroadcastCache()

            with self._s_lock:
                sock = self._s
            if sock is None:
                time.sleep(1)
                self._InitSocket()
                continue

            try:
                logging.debug("Checking for LCC data...")
                readable, _, _ = select.select([sock], [], [], 1.0)
                if not readable:
                    continue
                data = sock.recv(4096)
                if not data:
                    logging.warning('OpenLCB Hub socket closed by peer; reconnecting')
                    with self._s_lock:
                        if self._s is sock:
                            self._InitSocket()
                    time.sleep(1)
                    continue
                logging.debug('got data: "%s"', data)
                self._rcv_data += data.decode('ascii', errors='replace')
            except Exception:
                logging.exception('LCC data check failed')
                with self._s_lock:
                    if self._s is sock:
                        self._InitSocket()
                time.sleep(1)
                continue

            while True:
                self._rcv_data = self._rcv_data.lstrip()
                logging.debug('In recv queue: "%s"', self._rcv_data)
                semicolon_idx = self._rcv_data.find(';')
                if semicolon_idx == -1:
                    logging.debug('Recv buffer does not contain an end of frame')
                    break
                if not self._rcv_data.startswith(':X'):
                    # chop off invalid prefix data
                    self._rcv_data = self._rcv_data[semicolon_idx + 1:]
                    continue
                packet = self._rcv_data[:semicolon_idx]
                try:
                    self._ProcessCANPacket(packet)
                except Exception:
                    logging.exception('Failed to process packet "%s"', packet)
                self._rcv_data = self._rcv_data[semicolon_idx + 1:]

    def _ProcessCANPacket(self, packet):
        logging.debug('processing packet: "%s"', packet)
        if packet.startswith(':X'):
            packet = packet[2:]
        if packet.endswith(';'):
            packet = packet[:-1]
        logging.debug('Full packet: "%s"', packet)
        packet_parts = packet.split('N')
        if len(packet_parts) != 2:
            logging.error("Ignoring invalid packet")
            return
        header, data = packet_parts
        logging.debug('Header: "%s" Data: "%s"', header, data)
        try:
            header_int = int(header, 16)
        except ValueError:
            logging.error('Ignoring non-hex header')
            return
        if not (0 <= header_int <= 0x1FFFFFFF):
            logging.error('Ignoring out-of-range header')
            return
        if ((header_int >> 27) & 0x1) != 1:
            logging.debug('Ignoring non-openlcb frame')
            return
        hdr_frame_type = (header_int >> 24) & 0x7
        logging.debug('Frame type: %s', hdr_frame_type)
        if hdr_frame_type in (2, 3, 4, 5):
            logging.debug('Ignoring datagram frame (type %s)', hdr_frame_type)
            return
        elif hdr_frame_type in (0, 6):
            logging.debug('Ignoring reserved frame (type %s)', hdr_frame_type)
            return
        elif hdr_frame_type == 7:
            logging.debug('Ignoring stream frame (type %s)', hdr_frame_type)
            return
        elif hdr_frame_type != 1:
            logging.debug('Ignoring unknown frame (type %s)', hdr_frame_type)
            return
        can_mti = (header_int >> 12) & 0xFFF
        logging.debug("mti: 0x%x", can_mti)

        description = _MTI_DESCRIPTIONS.get(can_mti, 'Unknown Packet with MTI 0x%x' % can_mti)
        logging.debug('Processing incoming packet (%s)', description)
        if can_mti not in _INIT_COMPLETE_MTIS:
            return

        logging.info('Node %s booted; cache rebroadcast pending', header[-3:])
        self._last_node_init_time = time.time()

    def SetTriLightSignalHeadAppearance(self, mast_name, head_first_eventid, appearance, ignore_cache=False):
        if not ignore_cache:
            with self._cache_lock:
                if self._trilight_cache.get(mast_name) == (head_first_eventid, appearance):
                    logging.debug('  Aspect of %s is already %s', mast_name, appearance)
                    return
        event_offset = {
            HEAD_GREEN: 0,
            HEAD_YELLOW: 1,
            HEAD_RED: 2,
            HEAD_FLASHING_GREEN: 3,
            HEAD_FLASHING_YELLOW: 4,
            HEAD_FLASHING_RED: 5,
            HEAD_DARK: 6,
        }.get(appearance, 6)

        first_eventid = self._RemoveJunk(head_first_eventid)
        logging.debug('  Head\'s first EventId: %s', first_eventid)
        appearance_eventid = hex(int(first_eventid, base=16) + event_offset)
        # strip 0x from the front
        appearance_eventid = str(appearance_eventid)[2:].upper()
        # left pad with 0 until len matches original
        appearance_eventid = appearance_eventid.rjust(len(first_eventid), '0')
        logging.debug('  Appearance eventid: %s (first+%s)', appearance_eventid, event_offset)

        # TODO: get rid of this magic prefix for "send an eventid"
        can_frame = ':X195B46ADN{};\n'.format(
            self._RemoveJunk(appearance_eventid))
        self._Send(can_frame)
        with self._cache_lock:
            self._trilight_cache[mast_name] = (head_first_eventid, appearance)

    def SetLampAppearance(self, lamp_first_eventid, appearance, ignore_cache=False):
        assert appearance in ["ON", "FLASHING", "OFF"]

        if not ignore_cache:
            with self._cache_lock:
                if self._lamp_cache.get(lamp_first_eventid) == appearance:
                    logging.debug('  Appearance of lamp at address %s is already %s', lamp_first_eventid, appearance)
                    return

        logging.debug('CPL Appearance')
        event_offset = {
            "ON": 0,
            "FLASHING": 1,
            "OFF": 2,
        }.get(appearance, 2)

        first_eventid = self._RemoveJunk(lamp_first_eventid)
        logging.debug("  Lamp's first EventId: %s", first_eventid)
        appearance_eventid = hex(int(first_eventid, base=16) + event_offset)
        # strip 0x from the front
        appearance_eventid = str(appearance_eventid)[2:].upper()
        # left pad with 0 until len matches original
        appearance_eventid = appearance_eventid.rjust(len(first_eventid), '0')
        logging.debug('  Appearance eventid: %s (first+%s)', appearance_eventid, event_offset)

        # TODO: get rid of this magic prefix for "send an eventid"
        can_frame = ':X195B46ADN{};\n'.format(
            self._RemoveJunk(appearance_eventid))
        self._Send(can_frame)
        with self._cache_lock:
            self._lamp_cache[lamp_first_eventid] = appearance

    def _Send(self, frame):
        with self._s_lock:
            if self._s is None:
                self._InitSocket()
            if self._s is None:
                logging.error('Cannot send LCC CAN packet; socket not connected')
                return
            logging.info('  Sending LCC CAN packet %s', frame)
            try:
                self._s.sendall(frame.encode('ascii'))
            except Exception as e:
                logging.exception('Send to socket failed: %s', e)
                self._InitSocket()

    def _BroadcastCache(self):
        logging.info('Time to rebroadcast LCC cache')
        with self._cache_lock:
            trilight_items = list(self._trilight_cache.items())
            lamp_items = list(self._lamp_cache.items())
        for mast_name, (first_eventid, appearance) in trilight_items:
            self.SetTriLightSignalHeadAppearance(mast_name, first_eventid, appearance, ignore_cache=True)
        for lamp_first_eventid, appearance in lamp_items:
            self.SetLampAppearance(lamp_first_eventid, appearance, ignore_cache=True)


def _DetermineMastTypeAndHeads(mast, summary):
    """Translate a Mast + SignalSummary into a uniform per-head appearance dict.

    Returns a dict with:
        type: 'single_tri' | 'double_tri' | 'cpl'
        upper: HEAD_* string (single head color for single_tri/cpl, upper head for double_tri)
        lower: HEAD_* string or None (only for double_tri)
        lit: list of color names that should be displayed as illuminated
             (used by the editor's diagram to highlight the right LED)
    """
    appearance = summary.appearance or ''
    # appearance is either "X" or "X over Y" (from PrettyAppearance), where X/Y
    # are HEAD_* values with the 'HEAD_' prefix stripped.
    parts = [p.strip() for p in appearance.split(' over ')]

    if isinstance(mast, signal_config.DoubleHeadTriLightMast):
        upper = 'HEAD_' + parts[0] if parts and parts[0] else 'HEAD_DARK'
        lower = 'HEAD_' + parts[1] if len(parts) > 1 else 'HEAD_DARK'
        return {
            'type': 'double_tri',
            'upper': upper,
            'lower': lower,
            'lit': _HeadAppearanceToLitColors(upper) + _HeadAppearanceToLitColors(lower, suffix='_lower'),
        }
    if isinstance(mast, signal_config.SingleHeadCPLMast):
        upper = 'HEAD_' + parts[0] if parts and parts[0] else 'HEAD_DARK'
        return {
            'type': 'cpl',
            'upper': upper,
            'lower': None,
            'lit': _HeadAppearanceToLitColors(upper),
        }
    # default: SingleHeadTriLightMast
    upper = 'HEAD_' + parts[0] if parts and parts[0] else 'HEAD_DARK'
    return {
        'type': 'single_tri',
        'upper': upper,
        'lower': None,
        'lit': _HeadAppearanceToLitColors(upper),
    }


def _HeadAppearanceToLitColors(head_appearance, suffix=''):
    """Translate a HEAD_* value into a list of (color, flashing) markers.

    Returns a list of dicts like {'color': 'red', 'flashing': True, 'head': 'upper'|'lower'}.
    Used by the editor to know which LED dot to draw lit.
    `suffix` distinguishes upper vs lower for double-head masts.
    """
    head = 'lower' if suffix == '_lower' else 'upper'
    mapping = {
        'HEAD_GREEN':          ('green', False),
        'HEAD_FLASHING_GREEN': ('green', True),
        'HEAD_YELLOW':         ('yellow', False),
        'HEAD_FLASHING_YELLOW':('yellow', True),
        'HEAD_RED':            ('red', False),
        'HEAD_FLASHING_RED':   ('red', True),
        'HEAD_LUNAR':          ('lunar', False),
        'HEAD_DARK':           (None, False),
    }
    color, flashing = mapping.get(head_appearance, (None, False))
    if color is None:
        return []
    return [{'color': color, 'flashing': flashing, 'head': head}]


def _StartStatusServer(port):
    """Start a tiny HTTP server in a daemon thread that exposes /status."""
    import http.server
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != '/status' and self.path != '/status/':
                self.send_response(404)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(b'{"error":"not found"}')
                return

            with _status_lock:
                payload = json.dumps(_status_state).encode('utf-8')

            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            # CORS so the editor (running on a different port) can poll us.
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt, *args):
            # Don't spam stdout with every poll; route to logging instead.
            logging.debug('Status HTTP: ' + fmt, *args)

    server = http.server.ThreadingHTTPServer(('0.0.0.0', port), Handler)
    t = Thread(target=server.serve_forever, name='svl-status-http', daemon=True)
    t.start()
    logging.info('Signal status HTTP server listening on port %d', port)
    print('Signal status HTTP server listening on port %d' % port)


def Update(jmri_handle, openlcb_handle, reset_terminal=False):
    try:
        signal_masts_by_name = signal_config.LoadConfig(SIGNAL_CONFIG_FILE)

        context = LayoutContext(jmri_handle.GetCurrentTurnoutData(),
                                jmri_handle.GetCurrentSensorData(),
                                jmri_handle.GetMemoryVariables(),
                                signal_masts_by_name)

        table = prettytable.PrettyTable()
        table.field_names = ['Mast', 'Aspect', 'Appearance', 'Reason']

        # We rebuild the snapshot in a local dict, then atomically swap it
        # into _status_state so HTTP readers never see a half-updated state.
        new_masts = {}
        now = time.time()

        for mast_name in sorted(signal_masts_by_name.keys(), key=lambda s: s.lower()):
            mast = signal_masts_by_name[mast_name]
            logging.debug('Configuring signal mast %s', mast)
            if mast.PostToOpenlcb():
                summary = mast.PutAspect(context, layout_handle=openlcb_handle, jmri_for_mem=jmri_handle)
            else:
                summary = mast.PutAspect(context, layout_handle=jmri_handle, jmri_for_mem=jmri_handle)
            table.add_row([str(mast), summary.aspect, summary.appearance, summary.reason])

            head_info = _DetermineMastTypeAndHeads(mast, summary)
            new_masts[mast_name] = {
                'type': head_info['type'],
                'aspect': summary.aspect,
                'appearance': summary.appearance,
                'upper': head_info['upper'],
                'lower': head_info['lower'],
                'lit': head_info['lit'],
                'reason': summary.reason,
                'ts': now,
            }

        # Commit the per-mast snapshot before doing the dispatch-mode check —
        # that call can raise in the wild (e.g. memory var not in JMRI yet),
        # but the per-mast aspects are already valid and worth publishing.
        signaling_mode = 'block'
        signaling_mode_suffix = ' [Block Signaling]'
        with _status_lock:
            _status_state['masts'] = new_masts
            _status_state['last_update_ts'] = now
            _status_state['signaling_mode'] = signaling_mode

        try:
            if signal_config._DispatchSignalingMode(context):
                signaling_mode_suffix = ' [Dispatch Signaling]'
                signaling_mode = 'dispatch'
                with _status_lock:
                    _status_state['signaling_mode'] = signaling_mode
        except Exception:
            logging.exception('DispatchSignalingMode check failed; assuming block')

        if reset_terminal:
            print(chr(27) + "[2J")
        print('Signal Server Status' + signaling_mode_suffix)
        print(table)

    except Exception as e:
        logging.exception(e)
        print('ERROR!   ' + str(e) + '\n')
        traceback.print_exc()
        print('')


def ScrapePanels(interval_sec):
    driver = webdriver.Safari(quiet=True, keep_alive=False)
    USER_PANELS = 'http://127.0.0.1:3000/web/svg/userPanels/index.svg'
    try:
        driver.implicitly_wait(3)
        driver.get(USER_PANELS)
        urls = set()
        for link in driver.find_elements('tag name', 'a'):
            target = link.get_attribute('xlink:href')
            if '.svg' not in target:
                continue
            url = urllib.parse.urljoin(USER_PANELS, target)
            if url not in urls:
                urls.add(url)
                print('Adding URL', url)

        USE_THREADS = False

        if USE_THREADS:
            threads = []
            for url in urls:
                t = Thread(target=Scrape, args=(url,))
                t.daemon = True
                t.start()
                threads.append(t)

            for t in threads:
                t.join(10)
        else:
            for url in sorted(urls):
                driver.get(url)
                time.sleep(0.5)

    except:
        logging.exception('Webdriver failed')
        #raise
    finally:
        driver.quit()

def Scrape(url):
    driver = webdriver.Safari(quiet=True, keep_alive=False)
    try:
        driver.get(url)
        time.sleep(2)
    finally:
        driver.quit()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--fake_jmri', action='store_true')
    parser.add_argument('--pretty', action='store_true')
    parser.add_argument('--output_xml', action='store_true')
    parser.add_argument('--scrape_panel_interval_sec', type=int, default=20)
    parser.add_argument(
        '--status_port', type=int, default=0,
        help='If non-zero, start an HTTP server on this port exposing /status '
             'with current mast aspects (for the SVL Signal Editor diagram view).')
    args = parser.parse_args()

    logging_args = {
        'format': '%(asctime)s %(filename)s:%(lineno)d %(message)s',
        'level': logging.INFO,
    }
    # if args.pretty or args.output_xml:
    logging_args['handlers'] = [logging.handlers.RotatingFileHandler(
        'svl_signal_server.log', maxBytes=LOG_FILE_MAX_BYTES, backupCount=LOG_FILE_BACKUP_COUNT)]

    logging.basicConfig(**logging_args)

    if args.output_xml:
        OutputXML()
        return

    if args.fake_jmri:
        jmri_handle = jmri.FakeJMRI()
    else:
        jmri_handle = jmri.JMRI(SVL_JMRI_SERVER_HOST)

    # openlcb_network = openlcb_python.tcpolcblink.TcpToOlcbLink()
    # openlcb_network.host = 'localhost'
    # openlcb_network.port = 12021

    if SCRAPE_PANELS_ON_STARTUP:
        ScrapePanels(interval_sec=args.scrape_panel_interval_sec)

    openlcb_handle = OpenlcbLayoutHandle(None)

    if args.status_port:
        _StartStatusServer(args.status_port)

    while True:
        Update(jmri_handle, openlcb_handle, reset_terminal=args.pretty)
        if args.pretty:
            print('Last Update:', time.ctime(time.time()))
        time.sleep(SECONDS_BETWEEN_POLLS)


if __name__ == '__main__':
    main()
