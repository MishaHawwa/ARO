import unittest
import time
import json
from datetime import datetime, timezone

from app import (
    app,
    socketio,
    ACTIVE_EMERGENCIES,
    process_location_update,
    validate_coordinates,
    fetch_ambulances
)

class TestRealTimeTracking(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from engineio import packet as eio_packet
        from socketio import packet as sio_packet
        from flask_socketio.test_client import SocketIOTestClient
        
        orig_send_eio = socketio.server._send_eio_packet
        def patched_send_eio(eio_sid, epkt):
            c = SocketIOTestClient.clients.get(eio_sid)
            if c and epkt.packet_type == eio_packet.MESSAGE:
                try:
                    spkt = sio_packet.Packet(encoded_packet=epkt.data)
                    if spkt.packet_type == sio_packet.EVENT:
                        c.queue.append({'name': spkt.data[0], 'args': spkt.data[1:], 'namespace': spkt.namespace or '/'})
                except Exception:
                    pass
            orig_send_eio(eio_sid, epkt)
        socketio.server._send_eio_packet = patched_send_eio

    def setUp(self):
        app.config['TESTING'] = True
        self.client = app.test_client()
        self.socket_client = socketio.test_client(app)
        ACTIVE_EMERGENCIES.clear()

    def tearDown(self):
        if self.socket_client.is_connected():
            self.socket_client.disconnect()
        ACTIVE_EMERGENCIES.clear()

    def _create_test_emergency(self):
        """Helper to create an active emergency via the existing API endpoint."""
        res = self.client.post('/api/emergency', json={
            'type': 'Heart Attack',
            'location': {'lat': 12.8725, 'lng': 74.8440}
        })
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertIn('emergency_id', data)
        self.assertIn('tracking_token', data)
        self.assertIn('ambulance', data)
        return data

    # ---------------------------------------------------------
    # TEST SUITE A & B: Coordinate Validation & Backend Security
    # ---------------------------------------------------------
    def test_coordinate_validation_ranges(self):
        """Test latitude and longitude boundary validations."""
        valid, lat, lng = validate_coordinates(12.9716, 77.5946)
        self.assertTrue(valid)
        self.assertEqual(lat, 12.9716)

        # Out of bounds
        valid, _, _ = validate_coordinates(95.0, 77.0)
        self.assertFalse(valid)
        valid, _, _ = validate_coordinates(12.0, -185.0)
        self.assertFalse(valid)
        valid, _, _ = validate_coordinates("invalid", 77.0)
        self.assertFalse(valid)

    def test_unauthorized_ambulance_rejection(self):
        """A different ambulance cannot update an emergency assigned to another ambulance."""
        emg = self._create_test_emergency()
        emg_id = emg['emergency_id']
        assigned_amb_id = emg['ambulance']['id']
        impostor_amb_id = "00000000-0000-0000-0000-000000000000"

        success, res = process_location_update({
            'ambulance_id': impostor_amb_id,
            'emergency_id': emg_id,
            'latitude': 12.8730,
            'longitude': 74.8450
        })
        self.assertFalse(success)
        self.assertEqual(res['code'], 'UNAUTHORIZED_AMBULANCE')

    def test_invalid_tracking_token_rejection(self):
        """An update with a mismatched tracking authorization token is rejected."""
        emg = self._create_test_emergency()
        emg_id = emg['emergency_id']
        amb_id = emg['ambulance']['id']

        success, res = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': 'fake-invalid-token-12345',
            'latitude': 12.8730,
            'longitude': 74.8450
        })
        self.assertFalse(success)
        self.assertEqual(res['code'], 'UNAUTHORIZED')

    def test_out_of_order_and_stale_rejection(self):
        """Older coordinates cannot overwrite newer accepted positions, and excessively stale updates are rejected."""
        emg = self._create_test_emergency()
        emg_id = emg['emergency_id']
        amb_id = emg['ambulance']['id']

        # 1. Stale update (>90 seconds old)
        stale_time = time.time() - 120.0
        success, res = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'latitude': 12.8730,
            'longitude': 74.8450,
            'timestamp': stale_time
        })
        self.assertFalse(success)
        self.assertEqual(res['code'], 'STALE_READING')

        # 2. Accepted fresh update
        now = time.time()
        success, res = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'latitude': 12.8730,
            'longitude': 74.8450,
            'timestamp': now
        })
        self.assertTrue(success)

        # 3. Out-of-order update with an earlier timestamp
        time.sleep(0.8) # Wait to avoid rate-limiter
        success, res = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'latitude': 12.8740,
            'longitude': 74.8460,
            'timestamp': now - 5.0 # Earlier than accepted reading
        })
        self.assertFalse(success)
        self.assertEqual(res['code'], 'OUT_OF_ORDER')

    def test_impossible_teleportation_jump_rejection(self):
        """Reject physically impossible GPS jumps exceeding 250 km/h."""
        emg = self._create_test_emergency()
        emg_id = emg['emergency_id']
        amb_id = emg['ambulance']['id']

        now = time.time()
        success, _ = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'latitude': 12.8730,
            'longitude': 74.8450,
            'timestamp': now
        })
        self.assertTrue(success)

        # Sudden jump of 100 km within 1 second (~360,000 km/h)
        time.sleep(0.8)
        success, res = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'latitude': 13.8730, # ~110 km north
            'longitude': 74.8450,
            'timestamp': now + 1.0
        })
        self.assertFalse(success)
        self.assertEqual(res['code'], 'IMPOSSIBLE_JUMP')

    # ---------------------------------------------------------
    # TEST SUITE C: Real-Time Delivery & Room Isolation
    # ---------------------------------------------------------
    def test_room_isolation_and_snapshot_recovery(self):
        """Updates arrive only in the authorized emergency room; initial snapshot delivered upon subscribe."""
        emg1 = self._create_test_emergency()
        emg2 = self._create_test_emergency()

        client1 = socketio.test_client(app)
        client2 = socketio.test_client(app)

        # Client 1 subscribes to emergency 1
        client1.emit('tracking:subscribe', {
            'emergencyId': emg1['emergency_id'],
            'trackingToken': emg1['tracking_token']
        })
        received1 = client1.get_received()
        
        # Verify initial snapshot received
        initial_events = [e for e in received1 if e['name'] in ('tracking:initial_state', 'ambulance_update')]
        self.assertTrue(len(initial_events) >= 1)
        snapshot = initial_events[0]['args'][0]
        self.assertEqual(snapshot['emergencyId'], emg1['emergency_id'])

        # Client 2 subscribes to emergency 2
        client2.emit('tracking:subscribe', {
            'emergencyId': emg2['emergency_id'],
            'trackingToken': emg2['tracking_token']
        })
        _ = client2.get_received() # Clear initial events

        # Ambulance 1 publishes location update
        time.sleep(0.8)
        client_amb = socketio.test_client(app)
        client_amb.emit('ambulance:location:update', {
            'ambulanceId': emg1['ambulance']['id'],
            'emergencyId': emg1['emergency_id'],
            'trackingToken': emg1['tracking_token'],
            'latitude': 12.8750,
            'longitude': 74.8470,
            'accuracy': 6.5,
            'speed': 38.0,
            'heading': 45,
            'timestamp': datetime.now(timezone.utc).isoformat()
        })

        # Client 1 MUST receive the update
        events1 = client1.get_received()
        loc_updates1 = [e for e in events1 if e['name'] in ('ambulance:location:updated', 'ambulance_update')]
        self.assertTrue(len(loc_updates1) >= 1)
        update_payload = loc_updates1[0]['args'][0]
        self.assertEqual(update_payload['emergencyId'], emg1['emergency_id'])
        self.assertEqual(update_payload['latitude'], 12.8750)

        # Client 2 MUST NOT receive update for emergency 1 (Room Isolation verified!)
        events2 = client2.get_received()
        loc_updates2 = [e for e in events2 if e['name'] in ('ambulance:location:updated', 'ambulance_update')]
        self.assertEqual(len(loc_updates2), 0)

        client1.disconnect()
        client2.disconnect()
        client_amb.disconnect()

    # ---------------------------------------------------------
    # TEST SUITE E: Emergency Lifecycle & Rejection Rerouting
    # ---------------------------------------------------------
    def test_rejection_and_rerouting_lifecycle(self):
        """Declining an ambulance stops its tracking and cleanly reallocates to next ambulance."""
        emg = self._create_test_emergency()
        emg_id = emg['emergency_id']
        first_amb_id = emg['ambulance']['id']

        client_citizen = socketio.test_client(app)
        client_citizen.emit('tracking:subscribe', {
            'emergencyId': emg_id,
            'trackingToken': emg['tracking_token']
        })
        _ = client_citizen.get_received()

        # First ambulance declines
        res = self.client.post(f'/api/ambulance/{first_amb_id}/respond', json={
            'accepted': False,
            'emergency_id': emg_id,
            'patient_location': emg['patient_location'],
            'hospital': emg['hospital']
        })
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data['status'], 'declined')
        next_amb_id = data['next_ambulance']
        self.assertNotEqual(next_amb_id, first_amb_id)

        # Citizen client receives tracking:stopped for old unit and reroute update
        events = client_citizen.get_received()
        stopped_events = [e for e in events if e['name'] == 'tracking:stopped']
        self.assertTrue(len(stopped_events) >= 1)
        self.assertEqual(stopped_events[0]['args'][0]['reason'], 'ambulance_declined')

        # Active emergency in backend updated to next ambulance
        self.assertEqual(ACTIVE_EMERGENCIES[emg_id]['ambulance_id'], next_amb_id)

        # New ambulance can now publish updates
        time.sleep(0.8)
        success, payload = process_location_update({
            'ambulance_id': next_amb_id,
            'emergency_id': emg_id,
            'latitude': 12.8790,
            'longitude': 74.8490
        })
        self.assertTrue(success)
        self.assertEqual(payload['ambulanceId'], next_amb_id)

        client_citizen.disconnect()

    # ---------------------------------------------------------
    # TEST SUITE F: Unified Trip Room & Multi-Portal Tracking
    # ---------------------------------------------------------
    def test_join_trip_and_bidirectional_location_broadcast(self):
        """Citizen, Driver, and Hospital subscribe to trip room; driver & citizen coordinates broadcast to all."""
        emg = self._create_test_emergency()
        emg_id = emg['emergency_id']
        trip_id = emg.get('trip_id') or f"trip_{emg_id}"
        amb_id = emg['ambulance']['id']
        hosp_id = emg['hospital']['id']

        client_citizen = socketio.test_client(app)
        client_driver = socketio.test_client(app)
        client_hospital = socketio.test_client(app)

        # 1. All 3 portals join the unified trip room
        client_citizen.emit('join_trip', {'tripId': trip_id})
        client_driver.emit('join_trip', {'tripId': trip_id})
        client_hospital.emit('join_trip', {'tripId': trip_id})

        # Clear initial join snapshot packets
        _ = client_citizen.get_received()
        _ = client_driver.get_received()
        _ = client_hospital.get_received()

        # 2. Driver streams GPS coordinate
        time.sleep(0.8)
        now = time.time()
        client_driver.emit('update_location', {
            'tripId': trip_id,
            'ambulance_id': amb_id,
            'role': 'driver',
            'lat': 12.8735,
            'lng': 74.8455,
            'heading': 90.0,
            'speed': 45.0,
            'timestamp': now
        })

        # Verify all three clients receive location_broadcast
        citizen_events = client_citizen.get_received()
        driver_events = client_driver.get_received()
        hospital_events = client_hospital.get_received()

        citizen_broadcasts = [e for e in citizen_events if e['name'] == 'location_broadcast']
        hospital_broadcasts = [e for e in hospital_events if e['name'] == 'location_broadcast']

        self.assertTrue(len(citizen_broadcasts) >= 1)
        self.assertTrue(len(hospital_broadcasts) >= 1)
        self.assertEqual(citizen_broadcasts[0]['args'][0]['role'], 'driver')
        self.assertEqual(citizen_broadcasts[0]['args'][0]['heading'], 90.0)

        # 3. Citizen / Patient moves and emits updated location
        client_citizen.emit('update_location', {
            'tripId': trip_id,
            'role': 'citizen',
            'lat': 12.8728,
            'lng': 74.8445
        })

        driver_events_2 = client_driver.get_received()
        hospital_events_2 = client_hospital.get_received()

        driver_pat_broadcast = [e for e in driver_events_2 if e['name'] == 'location_broadcast' and e['args'][0].get('role') == 'citizen']
        hosp_pat_broadcast = [e for e in hospital_events_2 if e['name'] == 'location_broadcast' and e['args'][0].get('role') == 'citizen']

        self.assertTrue(len(driver_pat_broadcast) >= 1)
        self.assertTrue(len(hosp_pat_broadcast) >= 1)
        self.assertEqual(driver_pat_broadcast[0]['args'][0]['lat'], 12.8728)

        client_citizen.disconnect()
        client_driver.disconnect()
        client_hospital.disconnect()

    def test_hospital_portal_new_emergency_notification(self):
        """When an emergency is created, the assigned hospital receives hospital_new_emergency with trip_id."""
        hospitals = self.client.get('/api/hospitals').get_json()
        target_hospital = hospitals[0]
        
        client_hospital = socketio.test_client(app)
        client_hospital.emit('join_hospital', {'hospital_id': target_hospital['id']})
        _ = client_hospital.get_received()

        # Trigger emergency near hospital
        res = self.client.post('/api/emergency', json={
            'type': 'Heart Attack',
            'location': target_hospital['location']
        })
        self.assertEqual(res.status_code, 200)
        data = res.get_json()

        events = client_hospital.get_received()
        new_emg_events = [e for e in events if e['name'] == 'hospital_new_emergency']
        self.assertTrue(len(new_emg_events) >= 1)
        notif = new_emg_events[0]['args'][0]
        self.assertIn('trip_id', notif)
        self.assertEqual(notif['emergency_id'], data['emergency_id'])

        client_hospital.disconnect()

    def test_hospital_passcode_gate_api(self):
        """Passcode 1234 unlocks hospital radar; wrong passcode returns 401."""
        res_ok = self.client.post('/api/hospital/verify-passcode', json={'passcode': '1234'})
        self.assertEqual(res_ok.status_code, 200)
        self.assertTrue(res_ok.get_json().get('valid'))

        res_bad = self.client.post('/api/hospital/verify-passcode', json={'passcode': '0000'})
        self.assertEqual(res_bad.status_code, 401)
        self.assertFalse(res_bad.get_json().get('valid'))

    def test_stationary_eta_holds_constant(self):
        """Stationary ambulance (speed < 1.0 m/s or displacement < 5m) preserves distance and ETA without countdown."""
        emg = self._create_test_emergency()
        emg_id = emg['emergency_id']
        amb_id = emg['ambulance']['id']

        # Initial move
        time.sleep(0.8)
        now = time.time()
        success1, payload1 = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'latitude': 12.8730,
            'longitude': 74.8450,
            'speed': 10.0,
            'timestamp': now
        })
        self.assertTrue(success1)
        initial_eta = payload1['eta']
        initial_dist = payload1['distance_meters']

        # Stationary update: stationary speed 0.0 m/s, minimal displacement
        time.sleep(0.8)
        now2 = now + 1.0
        success2, payload2 = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'latitude': 12.873001,
            'longitude': 74.845001,
            'speed': 0.0,
            'timestamp': now2
        })
        self.assertTrue(success2)
        self.assertTrue(payload2['is_stationary'])
        self.assertEqual(payload2['eta'], initial_eta)
        self.assertEqual(payload2['distance_meters'], initial_dist)

    def test_idle_ambulance_gps_update(self):
        """Idle ambulance can publish initial hardware GPS before any assignment."""
        ambs = fetch_ambulances()
        first_amb = ambs[0]
        time.sleep(0.8)
        success, res = process_location_update({
            'ambulance_id': first_amb['id'],
            'latitude': 13.9800,
            'longitude': 74.5600,
            'speed': 0.0,
            'timestamp': time.time()
        })
        self.assertTrue(success)
        self.assertEqual(res['code'], 'IDLE_LOCATION_UPDATED')
        self.assertEqual(first_amb['location']['lat'], 13.9800)

    def test_emergency_missing_location_rejected(self):
        """Emergency creation without valid GPS coordinates is strictly rejected with 400."""
        res = self.client.post('/api/emergency', json={'type': 'Heart Attack'})
        self.assertEqual(res.status_code, 400)

    def test_sequential_movement_distance_eta_recalculation(self):
        """Sequential coordinate movement continuously updates stored position, recalculates remaining distance and ETA."""
        emg = self._create_test_emergency()
        emg_id = emg['emergency_id']
        amb_id = emg['ambulance']['id']

        # Tick 1: Initial moving position
        time.sleep(0.8)
        now1 = time.time()
        ok1, res1 = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'latitude': 12.8800,
            'longitude': 74.8500,
            'speed': 40.0,
            'timestamp': now1
        })
        self.assertTrue(ok1)
        self.assertFalse(res1.get('is_stationary'))
        dist1 = res1['distance_meters']
        eta1 = res1['eta']
        self.assertEqual(ACTIVE_EMERGENCIES[emg_id]['ambulance_location']['lat'], 12.8800)
        self.assertEqual(ACTIVE_EMERGENCIES[emg_id]['ambulance_location']['lng'], 74.8500)

        # Tick 2: Moved closer to patient (12.8725, 74.8440)
        time.sleep(0.8)
        now2 = now1 + 2.0
        ok2, res2 = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'latitude': 12.8760,
            'longitude': 74.8470,
            'speed': 45.0,
            'timestamp': now2
        })
        self.assertTrue(ok2)
        self.assertFalse(res2.get('is_stationary'))
        dist2 = res2['distance_meters']
        eta2 = res2['eta']
        self.assertLess(dist2, dist1)
        self.assertLessEqual(eta2, eta1)
        self.assertEqual(ACTIVE_EMERGENCIES[emg_id]['ambulance_location']['lat'], 12.8760)

        # Tick 3: Moved even closer to patient
        time.sleep(0.8)
        now3 = now2 + 2.0
        ok3, res3 = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'latitude': 12.8730,
            'longitude': 74.8445,
            'speed': 30.0,
            'timestamp': now3
        })
        self.assertTrue(ok3)
        self.assertFalse(res3.get('is_stationary'))
        dist3 = res3['distance_meters']
        self.assertLess(dist3, dist2)
        self.assertEqual(ACTIVE_EMERGENCIES[emg_id]['ambulance_location']['lat'], 12.8730)

    def test_driver_update_location_replaces_anjumanabad_and_recalculates(self):
        """Driver update_location updates both AMBULANCES and ACTIVE_EMERGENCIES away from Anjumanabad, recalculating distance & ETA."""
        res = self.client.post('/api/emergency', json={
            'type': 'Heart Attack',
            'location': {'lat': 13.9850, 'lng': 74.5580}
        })
        self.assertEqual(res.status_code, 200)
        emg = res.get_json()
        emg_id = emg['emergency_id']
        amb_id = emg['ambulance']['id']

        # Join trip room on socket client
        self.socket_client.emit('join_trip', {'tripId': f"trip_{emg_id}"})
        time.sleep(0.1)

        # Real GPS coordinate from device (away from Anjumanabad 13.9780, 74.5520)
        real_lat1 = 14.0120
        real_lng1 = 74.5850
        time.sleep(0.8)
        now1 = time.time()

        self.socket_client.emit('update_location', {
            'role': 'driver',
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tripId': f"trip_{emg_id}",
            'lat': real_lat1,
            'lng': real_lng1,
            'speed': 45.0,
            'heading': 180,
            'timestamp': now1
        })
        time.sleep(0.2)

        # Verify in-memory state updated away from Anjumanabad
        self.assertEqual(ACTIVE_EMERGENCIES[emg_id]['ambulance_location']['lat'], real_lat1)
        self.assertEqual(ACTIVE_EMERGENCIES[emg_id]['ambulance_location']['lng'], real_lng1)
        fleet_amb = next(a for a in fetch_ambulances() if a['id'] == amb_id)
        self.assertEqual(fleet_amb['location']['lat'], real_lat1)
        self.assertEqual(fleet_amb['location']['lng'], real_lng1)

        dist1 = ACTIVE_EMERGENCIES[emg_id]['remaining_distance_meters']
        eta1 = ACTIVE_EMERGENCIES[emg_id]['remaining_eta_seconds']
        self.assertIsNotNone(dist1)
        self.assertIsNotNone(eta1)

        # Driver physically moves closer to patient (~60m movement in 2s, ~110 km/h)
        real_lat2 = 14.0116
        real_lng2 = 74.5846
        time.sleep(0.8)
        now2 = now1 + 2.0

        self.socket_client.emit('update_location', {
            'role': 'driver',
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tripId': f"trip_{emg_id}",
            'lat': real_lat2,
            'lng': real_lng2,
            'speed': 45.0,
            'heading': 185,
            'timestamp': now2
        })
        time.sleep(0.2)

        # Verify position updated and distance/ETA recalculated dynamically
        self.assertEqual(ACTIVE_EMERGENCIES[emg_id]['ambulance_location']['lat'], real_lat2)
        self.assertEqual(ACTIVE_EMERGENCIES[emg_id]['ambulance_location']['lng'], real_lng2)
        dist2 = ACTIVE_EMERGENCIES[emg_id]['remaining_distance_meters']
        eta2 = ACTIVE_EMERGENCIES[emg_id]['remaining_eta_seconds']
        self.assertLess(dist2, dist1)
        self.assertLess(eta2, eta1)

        # Verify broadcast packet received has all required fields
        received = self.socket_client.get_received()
        broadcast_events = [e for e in received if e['name'] == 'location_broadcast']
        self.assertTrue(len(broadcast_events) > 0)
        last_bcast = broadcast_events[-1]['args'][0]
        self.assertIn('distance_meters', last_bcast)
        self.assertIn('eta_seconds', last_bcast)
        self.assertIn('ambulance_location', last_bcast)
        self.assertIn('patient_location', last_bcast)
        self.assertEqual(last_bcast['ambulance_location']['lat'], real_lat2)

    # ---------------------------------------------------------
    # TEST SUITE G: Bhatkal <-> Honnavar Road Routing & Deviation
    # ---------------------------------------------------------
    @staticmethod
    def _mock_osrm_urlopen_factory(captured_urls=None):
        import io
        from unittest.mock import MagicMock

        # Multi-point GeoJSON [lng, lat] coastal highway corridor between Bhatkal & Honnavar
        bhatkal_to_honnavar_coords = [
            [74.5520, 13.9780],  # Bhatkal
            [74.5410, 14.0150],  # Shirali bend
            [74.5120, 14.0750],  # Murdeshwar turn
            [74.4890, 14.1320],  # Manki
            [74.4690, 14.2050],  # Kasarkod bridge
            [74.4530, 14.2770],  # Honnavar
        ]
        rerouted_coords = [
            [74.4940, 14.1320],
            [74.5250, 14.0500],
            [74.5565, 13.9745],
        ]

        def fake_urlopen(req, context=None, timeout=None):
            url = req.full_url if hasattr(req, 'full_url') else str(req)
            if captured_urls is not None:
                captured_urls.append(url)
            if 'router.project-osrm.org' in url:
                # Reverse coordinates if request goes Honnavar -> Bhatkal
                origin_part = url.split(';')[0]
                is_honnavar_origin = '14.27' in origin_part or '14.28' in origin_part
                if '74.494' in origin_part:
                    coords = rerouted_coords
                    dist_m, dur_s = 19800.0, 1450.0
                else:
                    coords = list(reversed(bhatkal_to_honnavar_coords)) if is_honnavar_origin else bhatkal_to_honnavar_coords
                    dist_m, dur_s = 39420.0, 2840.0
                body = json.dumps({
                    'code': 'Ok',
                    'routes': [{
                        'distance': dist_m,
                        'duration': dur_s,
                        'geometry': {
                            'type': 'LineString',
                            'coordinates': coords
                        }
                    }]
                }).encode('utf-8')
                resp = MagicMock()
                resp.status = 200
                resp.read.return_value = body
                resp.__enter__.return_value = resp
                resp.__exit__.return_value = False
                return resp
            raise OSError("Simulated offline external service")

        return fake_urlopen

    def test_route_endpoint_geojson_parsing_and_coord_order(self):
        """POST /api/route sends lng,lat to OSRM and returns Leaflet [lat,lng] road geometry + distance + duration."""
        from unittest.mock import patch
        import app as app_mod
        app_mod._osrm_cache.clear()
        captured = []

        with patch('urllib.request.urlopen', side_effect=self._mock_osrm_urlopen_factory(captured)):
            res = self.client.post('/api/route', json={
                'origin': {'lat': 13.9780, 'lng': 74.5520},
                'destination': {'lat': 14.2770, 'lng': 74.4530}
            })

        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['source'], 'osrm')
        self.assertEqual(data['distance_meters'], 39420)
        self.assertEqual(data['distance_km'], 39.42)
        self.assertEqual(data['duration_seconds'], 2840)
        self.assertEqual(data['eta_minutes'], 47)
        self.assertEqual(len(data['points']), 6)
        # First point must be {lat: 13.978, lng: 74.552} (converted from [lng, lat])
        self.assertAlmostEqual(data['points'][0]['lat'], 13.9780, places=4)
        self.assertAlmostEqual(data['points'][0]['lng'], 74.5520, places=4)
        # Verify OSRM URL used longitude,latitude order
        osrm_urls = [u for u in captured if 'router.project-osrm.org' in u]
        self.assertTrue(len(osrm_urls) == 1)
        self.assertIn('74.552,13.978;74.453,14.277', osrm_urls[0])

    def test_scenario_1_emergency_in_honnavar_ambulance_in_bhatkal(self):
        """Scenario 1: Emergency in Honnavar + Ambulance in Bhatkal computes and broadcasts Bhatkal->Honnavar road route."""
        from unittest.mock import patch
        import app as app_mod
        app_mod._osrm_cache.clear()
        app_mod._ambulances_cache = {'data': None, 'time': 0}

        # Mark Honnavar fleet busy so a Bhatkal ambulance is dispatched to Honnavar emergency
        for a in app_mod.DEFAULT_AMBULANCES:
            a['available'] = not a['id'].startswith('h1')
            a['driver_status'] = 'busy' if a['id'].startswith('h1') else 'idle'

        driver_sock = socketio.test_client(app)
        bhatkal_amb_id = 'b1c0d054-8d8a-42d6-b4fc-aecfb77f0007'
        driver_sock.emit('join_ambulance', {'ambulance_id': bhatkal_amb_id})
        _ = driver_sock.get_received()

        with patch('urllib.request.urlopen', side_effect=self._mock_osrm_urlopen_factory()):
            res = self.client.post('/api/emergency', json={
                'type': 'Accident',
                'location': {'lat': 14.2770, 'lng': 74.4530}  # Honnavar
            })
            self.assertEqual(res.status_code, 200)
            emg = res.get_json()

            self.assertEqual(emg['route_source'], 'osrm')
            self.assertTrue(len(emg['route_geometry']) >= 6)
            self.assertEqual(emg['distance_km'], 39.42)
            self.assertEqual(emg['eta'], 47)
            self.assertIn('ml_eta', emg)

            # Ambulance driver accepts from Bhatkal
            acc_res = self.client.post(f"/api/ambulance/{emg['ambulance']['id']}/respond", json={
                'accepted': True,
                'emergency_id': emg['emergency_id'],
                'lat': 13.9780,
                'lng': 74.5520
            })
            self.assertEqual(acc_res.status_code, 200)
            acc_json = acc_res.get_json()
            self.assertEqual(acc_json['status'], 'accepted')
            self.assertEqual(acc_json['route_source'], 'osrm')
            self.assertTrue(len(acc_json['route_geometry']) >= 6)

        # Verify driver received new_assignment with road route
        driver_events = driver_sock.get_received()
        assign_events = [e for e in driver_events if e['name'] == 'new_assignment']
        self.assertTrue(len(assign_events) >= 1)
        self.assertTrue(len(assign_events[0]['args'][0].get('route_geometry') or []) >= 6)

        driver_sock.disconnect()
        for a in app_mod.DEFAULT_AMBULANCES:
            a['available'] = True
            a['driver_status'] = 'idle'

    def test_scenario_2_honnavar_to_bhatkal_movement_and_deviation_reroute(self):
        """Scenario 2: Emergency in Bhatkal, Ambulance in Honnavar -> road progression + deviation triggers OSRM reroute."""
        from unittest.mock import patch
        import app as app_mod
        app_mod._osrm_cache.clear()
        app_mod._ambulances_cache = {'data': None, 'time': 0}

        # Mark Bhatkal & Mangalore busy so Honnavar unit responds to Bhatkal emergency
        for a in app_mod.DEFAULT_AMBULANCES:
            a['available'] = a['id'].startswith('h1')
            a['driver_status'] = 'idle' if a['id'].startswith('h1') else 'busy'

        with patch('urllib.request.urlopen', side_effect=self._mock_osrm_urlopen_factory()):
            res = self.client.post('/api/emergency', json={
                'type': 'Stroke',
                'location': {'lat': 13.9745, 'lng': 74.5565}  # Bhatkal
            })
            self.assertEqual(res.status_code, 200)
            emg = res.get_json()
            emg_id = emg['emergency_id']
            amb_id = emg['ambulance']['id']
            trip_id = emg['trip_id']

            citizen_sock = socketio.test_client(app)
            citizen_sock.emit('join_trip', {'tripId': trip_id})
            _ = citizen_sock.get_received()

            # Step 1: On-route movement past Murdeshwar turn along polyline
            time.sleep(0.8)
            now1 = time.time()
            ok1, p1 = process_location_update({
                'ambulance_id': amb_id,
                'emergency_id': emg_id,
                'latitude': 14.1320,
                'longitude': 74.4890,
                'speed': 48.0,
                'speed_unit': 'kmh',
                'timestamp': now1
            })
            self.assertTrue(ok1)
            self.assertLess(p1['distance_meters'], p1['total_distance_meters'])
            self.assertFalse(p1['route_recalculated'])

            # Step 2: Ambulance deviates ~540m east off coastal highway polyline after throttle (~65 km/h in 30s)
            ACTIVE_EMERGENCIES[emg_id]['last_route_fetch_ts'] = now1 - 20.0
            time.sleep(0.8)
            now2 = now1 + 30.0
            ok2, p2 = process_location_update({
                'ambulance_id': amb_id,
                'emergency_id': emg_id,
                'latitude': 14.1320,
                'longitude': 74.4940,
                'speed': 42.0,
                'speed_unit': 'kmh',
                'timestamp': now2
            })
            self.assertTrue(ok2)
            self.assertTrue(p2['route_recalculated'])
            self.assertGreater(p2['deviation_meters'], 75.0)
            self.assertEqual(len(p2['route_geometry']), 3)

            # Citizen received updated route geometry and dynamic ETA/distance
            c_events = [e for e in citizen_sock.get_received() if e['name'] == 'location_broadcast']
            self.assertTrue(len(c_events) >= 2)
            self.assertTrue(c_events[-1]['args'][0]['route_recalculated'])

            # Simulate socket disconnect & reconnect snapshot recovery
            citizen_sock.disconnect()
            citizen_sock_2 = socketio.test_client(app)
            citizen_sock_2.emit('join_trip', {'tripId': trip_id})
            rec2 = citizen_sock_2.get_received()
            snap_events = [e for e in rec2 if e['name'] == 'tracking:initial_state']
            self.assertTrue(len(snap_events) >= 1)
            snap = snap_events[0]['args'][0]
            self.assertEqual(len(snap['route_geometry']), 3)
            self.assertEqual(snap['route_source'], 'osrm')

            citizen_sock_2.disconnect()

        for a in app_mod.DEFAULT_AMBULANCES:
            a['available'] = True
            a['driver_status'] = 'idle'

    def test_route_endpoint_validation_and_unavailable_handling(self):
        """POST /api/route rejects invalid coords with 400 and returns 503 when routing engine fails without fabricating lines."""
        import app as app_mod
        app_mod._osrm_cache.clear()

        bad_res = self.client.post('/api/route', json={
            'origin': {'lat': 999.0, 'lng': 74.55},
            'destination': {'lat': 14.27, 'lng': 74.45}
        })
        self.assertEqual(bad_res.status_code, 400)
        self.assertEqual(bad_res.get_json()['source'], 'invalid_coordinates')

        fail_res = self.client.post('/api/route', json={
            'origin': {'lat': 13.9780, 'lng': 74.5520},
            'destination': {'lat': 14.2770, 'lng': 74.4530}
        })
        self.assertEqual(fail_res.status_code, 503)
        fail_json = fail_res.get_json()
        self.assertFalse(fail_json['ok'])
        self.assertEqual(fail_json['source'], 'unavailable')
        self.assertNotIn('points', fail_json)

if __name__ == '__main__':
    unittest.main()
