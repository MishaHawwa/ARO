import unittest
import time
import json
from datetime import datetime, timezone

from app import (
    app,
    socketio,
    ACTIVE_EMERGENCIES,
    _ambulance_rate_limits,
    _route_update_limits,
    _idle_ambulance_tracking,
    process_location_update,
    validate_coordinates,
    validate_route_geometry,
    fetch_ambulances
)

class TestRealTimeTracking(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import copy
        import app as app_mod
        cls._orig_default_ambulances = copy.deepcopy(app_mod.DEFAULT_AMBULANCES)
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
        import copy
        import app as app_mod
        app.config['TESTING'] = True
        self.client = app.test_client()
        self.socket_client = socketio.test_client(app)
        ACTIVE_EMERGENCIES.clear()
        _ambulance_rate_limits.clear()
        _route_update_limits.clear()
        _idle_ambulance_tracking.clear()
        app_mod.DEFAULT_AMBULANCES[:] = copy.deepcopy(self._orig_default_ambulances)
        app_mod._ambulances_cache = {'data': None, 'time': 0}
        app_mod._osrm_cache.clear()

    def tearDown(self):
        if self.socket_client.is_connected():
            self.socket_client.disconnect()
        ACTIVE_EMERGENCIES.clear()
        _ambulance_rate_limits.clear()
        _route_update_limits.clear()
        _idle_ambulance_tracking.clear()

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
            'tracking_token': emg['tracking_token'],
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
            'tracking_token': emg['tracking_token'],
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
            'tracking_token': emg['tracking_token'],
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
            'tracking_token': emg['tracking_token'],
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
            'tracking_token': emg['tracking_token'],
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
            'tracking_token': emg['tracking_token'],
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

        # New ambulance can now publish updates with preserved tracking token
        time.sleep(0.8)
        success, payload = process_location_update({
            'ambulance_id': next_amb_id,
            'emergency_id': emg_id,
            'tracking_token': emg['tracking_token'],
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

        # 1. All 3 portals join the unified trip room with valid trackingToken
        tok = emg['tracking_token']
        client_citizen.emit('join_trip', {'tripId': trip_id, 'trackingToken': tok})
        client_driver.emit('join_trip', {'tripId': trip_id, 'trackingToken': tok})
        client_hospital.emit('join_trip', {'tripId': trip_id, 'trackingToken': tok})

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
            'trackingToken': tok,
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
            'trackingToken': tok,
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
        """When an emergency is created, the assigned authenticated hospital receives hospital_new_emergency with trip_id."""
        hospitals = self.client.get('/api/hospitals').get_json()
        target_hospital = hospitals[0]
        auth_res = self.client.post('/api/hospital/verify-passcode', json={'passcode': '1234'})
        self.assertEqual(auth_res.status_code, 200)
        hosp_token = auth_res.get_json()['hospital_token']
        
        client_hospital = socketio.test_client(app)
        client_hospital.emit('join_hospital', {'hospital_id': target_hospital['id'], 'hospital_token': hosp_token})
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
            'tracking_token': emg['tracking_token'],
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
            'tracking_token': emg['tracking_token'],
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
            'tracking_token': emg['tracking_token'],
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
            'tracking_token': emg['tracking_token'],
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
            'tracking_token': emg['tracking_token'],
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

        # Join trip room on socket client with valid token
        self.socket_client.emit('join_trip', {'tripId': f"trip_{emg_id}", 'trackingToken': emg['tracking_token']})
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
            'trackingToken': emg['tracking_token'],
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
            'trackingToken': emg['tracking_token'],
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

        bhatkal_amb_id = 'b1c0d054-8d8a-42d6-b4fc-aecfb77f0007'
        # Mark other units busy so Bhatkal unit is dispatched to Honnavar emergency
        for a in app_mod.DEFAULT_AMBULANCES:
            is_target = (a['id'] == bhatkal_amb_id)
            a['available'] = is_target
            a['driver_status'] = 'idle' if is_target else 'busy'

        driver_sock = socketio.test_client(app)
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
                'tracking_token': emg['tracking_token'],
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
            citizen_sock.emit('join_trip', {'tripId': trip_id, 'trackingToken': emg['tracking_token']})
            _ = citizen_sock.get_received()

            # Step 1: On-route movement past Murdeshwar turn along polyline
            time.sleep(0.8)
            now1 = time.time() - 40.0
            ok1, p1 = process_location_update({
                'ambulance_id': amb_id,
                'emergency_id': emg_id,
                'tracking_token': emg['tracking_token'],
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
                'tracking_token': emg['tracking_token'],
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
            citizen_sock_2.emit('join_trip', {'tripId': trip_id, 'trackingToken': emg['tracking_token']})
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

    # ---------------------------------------------------------
    # TEST SUITE H: Dual-Portal Shared Route, Snapshot, Multi-Emergency, Reconnect & Completion
    # ---------------------------------------------------------
    def test_dual_portal_shared_route_sync_and_live_movement(self):
        """Backend shares driver's recalculated OSRM route, location updates, and completion events cleanly with Patient Portal."""
        from unittest.mock import patch
        import app as app_mod
        app_mod._osrm_cache.clear()
        app_mod._ambulances_cache = {'data': None, 'time': 0}

        with patch('urllib.request.urlopen', side_effect=self._mock_osrm_urlopen_factory()):
            res = self.client.post('/api/emergency', json={
                'type': 'Accident',
                'location': {'lat': 14.2770, 'lng': 74.4530}
            })
            self.assertEqual(res.status_code, 200)
            emg = res.get_json()
            emg_id = emg['emergency_id']
            amb_id = emg['ambulance']['id']
            trip_id = emg['trip_id']

            driver_sock = socketio.test_client(app)
            patient_sock = socketio.test_client(app)

            driver_sock.emit('join_trip', {'tripId': trip_id, 'trackingToken': emg['tracking_token']})
            patient_sock.emit('join_trip', {'tripId': trip_id, 'trackingToken': emg['tracking_token']})
            patient_sock.emit('tracking:subscribe', {'emergencyId': emg_id, 'trackingToken': emg['tracking_token']})
            _ = driver_sock.get_received()
            _ = patient_sock.get_received()

            # Driver recalculates a fresh route (even inside rate-limit window) and pushes via update_location
            driver_route = [
                [14.0150, 74.5410],
                [14.0950, 74.5020],
                [14.1850, 74.4750],
                [14.2770, 74.4530]
            ]
            t1 = time.time() - 80.0
            driver_sock.emit('update_location', {
                'role': 'driver',
                'ambulance_id': amb_id,
                'emergency_id': emg_id,
                'tripId': trip_id,
                'trackingToken': emg['tracking_token'],
                'lat': 14.0150,
                'lng': 74.5410,
                'speed': 44.0,
                'speed_unit': 'kmh',
                'heading': 330,
                'route_geometry': driver_route,
                'route_source': 'osrm',
                'route_recalculated': True,
                'distance_km': 31.2,
                'distance_meters': 31200,
                'total_distance_km': 31.2,
                'total_distance_meters': 31200,
                'eta': 36,
                'eta_seconds': 2160,
                'timestamp': t1
            })
            time.sleep(0.15)

            pat_events = patient_sock.get_received()
            pat_bcasts = [e for e in pat_events if e['name'] == 'location_broadcast']
            self.assertTrue(len(pat_bcasts) >= 1)
            last_p = pat_bcasts[-1]['args'][0]
            self.assertTrue(last_p['route_recalculated'])
            self.assertEqual(len(last_p['route_geometry']), 4)
            self.assertAlmostEqual(last_p['route_geometry'][0]['lat'], 14.0150, places=4)
            self.assertEqual(last_p['ambulance_location']['lat'], 14.0150)

            # Verify GET /api/emergency/<id> requires X-Tracking-Token header and returns shared backend state
            unauth_snap = self.client.get(f'/api/emergency/{emg_id}')
            self.assertEqual(unauth_snap.status_code, 401)
            snap_res = self.client.get(
                f'/api/emergency/{emg_id}',
                headers={'X-Tracking-Token': emg['tracking_token']}
            )
            self.assertEqual(snap_res.status_code, 200)
            snap_json = snap_res.get_json()
            self.assertEqual(len(snap_json['route_geometry']), 4)
            self.assertAlmostEqual(snap_json['ambulance_location']['lat'], 14.0150, places=4)

            # Disconnect patient socket while driver keeps moving closer (~2.5km north over 75s = ~120 km/h)
            patient_sock.disconnect()
            time.sleep(0.8)
            driver_sock.emit('update_location', {
                'role': 'driver',
                'ambulance_id': amb_id,
                'emergency_id': emg_id,
                'tripId': trip_id,
                'trackingToken': emg['tracking_token'],
                'lat': 14.0350,
                'lng': 74.5315,
                'speed': 50.0,
                'speed_unit': 'kmh',
                'heading': 335,
                'timestamp': t1 + 75.0
            })
            time.sleep(0.15)

            # Patient reconnects and immediately receives latest position & shared route
            patient_sock_re = socketio.test_client(app)
            patient_sock_re.emit('join_trip', {'tripId': trip_id, 'trackingToken': emg['tracking_token']})
            re_events = patient_sock_re.get_received()
            re_snaps = [e for e in re_events if e['name'] == 'tracking:initial_state']
            self.assertTrue(len(re_snaps) >= 1)
            re_snap = re_snaps[-1]['args'][0]
            self.assertAlmostEqual(re_snap['location']['lat'], 14.0350, places=4)
            self.assertEqual(len(re_snap['route_geometry']), 4)
            self.assertLess(re_snap['distance_meters'], 31200)

            # Phase transition: en_route_to_hospital -> arrived_at_hospital
            _ = patient_sock_re.get_received()
            st1 = self.client.post(f'/api/ambulance/{amb_id}/status', json={
                'status': 'en_route_to_hospital',
                'emergency_id': emg_id,
                'tracking_token': emg['tracking_token']
            })
            self.assertEqual(st1.status_code, 200)
            phase_events = [e for e in patient_sock_re.get_received() if e['name'] == 'location_broadcast']
            self.assertTrue(any(ev['args'][0].get('phase') == 'to_hospital' for ev in phase_events))

            st2 = self.client.post(f'/api/ambulance/{amb_id}/status', json={
                'status': 'arrived_at_hospital',
                'emergency_id': emg_id,
                'tracking_token': emg['tracking_token']
            })
            self.assertEqual(st2.status_code, 200)
            arr_events = patient_sock_re.get_received()
            self.assertTrue(any(e['name'] == 'ambulance_arrived' for e in arr_events))
            self.assertTrue(any(e['name'] == 'tracking:stopped' for e in arr_events))

            driver_sock.disconnect()
            patient_sock_re.disconnect()

    # ---------------------------------------------------------
    # TEST SUITE I: Production Security, Validation & Global Independence Audit
    # ---------------------------------------------------------
    def test_missing_and_future_timestamps_and_accuracy_filtering(self):
        """Reject future/invalid timestamps, enforce server jump check when timestamp omitted, and reject coarse accuracy."""
        emg = self._create_test_emergency()
        emg_id = emg['emergency_id']
        amb_id = emg['ambulance']['id']

        # 1. Future timestamp (> +15s) rejected
        ok_f, res_f = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 12.8740,
            'longitude': 74.8450,
            'timestamp': time.time() + 120.0
        })
        self.assertFalse(ok_f)
        self.assertEqual(res_f['code'], 'FUTURE_TIMESTAMP')

        # 2. Malformed timestamp rejected
        ok_m, res_m = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 12.8740,
            'longitude': 74.8450,
            'timestamp': 'not-a-timestamp'
        })
        self.assertFalse(ok_m)
        self.assertEqual(res_m['code'], 'INVALID_TIMESTAMP')

        # 3. Poor GPS accuracy (> 250m) and negative accuracy rejected
        ok_acc1, res_acc1 = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 12.8740,
            'longitude': 74.8450,
            'accuracy': 1200.0
        })
        self.assertFalse(ok_acc1)
        self.assertEqual(res_acc1['code'], 'POOR_GPS_ACCURACY')

        ok_acc2, res_acc2 = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 12.8740,
            'longitude': 74.8450,
            'accuracy': -5.0
        })
        self.assertFalse(ok_acc2)
        self.assertEqual(res_acc2['code'], 'POOR_GPS_ACCURACY')

        # 4. Missing timestamp accepted cleanly for first valid fix, but 2nd fix without timestamp still enforces jump check
        ok1, _ = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 12.8740,
            'longitude': 74.8450,
            'accuracy': 10.0
        })
        self.assertTrue(ok1)

        time.sleep(0.8)
        ok_jump, res_jump = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 13.8740,  # ~111 km jump in ~0.8s with omitted timestamp
            'longitude': 74.8450,
            'accuracy': 10.0
        })
        self.assertFalse(ok_jump)
        self.assertEqual(res_jump['code'], 'IMPOSSIBLE_JUMP')

    def test_idle_gps_validation_and_jump_recovery(self):
        """Idle units enforce poor-accuracy/future-ts checks; consistent 2nd reading recovers from impossible-jump block."""
        amb = fetch_ambulances()[0]
        amb_id = amb['id']

        ok_bad_idle, res_bad_idle = process_location_update({
            'ambulance_id': amb_id,
            'latitude': 13.9800,
            'longitude': 74.5600,
            'accuracy': 900.0
        })
        self.assertFalse(ok_bad_idle)
        self.assertEqual(res_bad_idle['code'], 'POOR_GPS_ACCURACY')

        # Now test jump recovery on active emergency: spurious jump rejected, 2nd consistent fix recovers cleanly
        emg = self._create_test_emergency()
        e_id = emg['emergency_id']
        a_id = emg['ambulance']['id']

        t0 = time.time() - 5.0
        ok0, _ = process_location_update({
            'ambulance_id': a_id,
            'emergency_id': e_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 12.8730,
            'longitude': 74.8450,
            'accuracy': 8.0,
            'timestamp': t0
        })
        self.assertTrue(ok0)

        # Single teleportation jump -> rejected
        time.sleep(0.8)
        ok_spurious, res_spurious = process_location_update({
            'ambulance_id': a_id,
            'emergency_id': e_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 13.5000,
            'longitude': 75.2000,
            'accuracy': 12.0,
            'timestamp': t0 + 1.0
        })
        self.assertFalse(ok_spurious)
        self.assertEqual(res_spurious['code'], 'IMPOSSIBLE_JUMP')

        # 2nd consistent reading near recovered location -> succeeds without permanent lockout!
        time.sleep(0.8)
        ok_rec, _ = process_location_update({
            'ambulance_id': a_id,
            'emergency_id': e_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 13.5001,
            'longitude': 75.2001,
            'accuracy': 10.0,
            'timestamp': t0 + 2.5
        })
        self.assertTrue(ok_rec)
        self.assertAlmostEqual(ACTIVE_EMERGENCIES[e_id]['ambulance_location']['lat'], 13.5001, places=4)

    def test_route_validation_flooding_and_stale_replacement(self):
        """Reject malformed/oversized routes, block route_recalculated flooding, and block stale phase/timestamp routes."""
        emg = self._create_test_emergency()
        emg_id = emg['emergency_id']
        amb_id = emg['ambulance']['id']

        # 1. Oversized route (> 2500 points) rejected
        huge_route = [[12.8730, 74.8450] for _ in range(2505)]
        ok_huge, res_huge = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 12.8730,
            'longitude': 74.8450,
            'route_geometry': huge_route,
            'route_recalculated': True
        })
        self.assertFalse(ok_huge)
        self.assertEqual(res_huge['code'], 'INVALID_ROUTE_GEOMETRY')

        # 2. Malformed coordinates / <2 points rejected
        ok_bad, res_bad = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 12.8730,
            'longitude': 74.8450,
            'route_geometry': [{'lat': 12.8730, 'lng': 74.8450}],
            'route_recalculated': True
        })
        self.assertFalse(ok_bad)
        self.assertEqual(res_bad['code'], 'INVALID_ROUTE_GEOMETRY')

        # 3. Valid recalculated route accepted
        t_valid = time.time() - 5.0
        valid_route = [[12.8730, 74.8450], [12.8728, 74.8445], [12.8725, 74.8440]]
        ok_r1, p_r1 = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 12.8730,
            'longitude': 74.8450,
            'route_geometry': valid_route,
            'route_source': 'osrm',
            'route_recalculated': True,
            'timestamp': t_valid
        })
        self.assertTrue(ok_r1)
        self.assertTrue(p_r1['route_recalculated'])

        # 4. Immediate 2nd route_recalculated flood blocked by separate route throttle (no GPS rate-limit bypass)
        ok_flood, res_flood = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 12.8731,
            'longitude': 74.8451,
            'route_geometry': valid_route,
            'route_source': 'osrm',
            'route_recalculated': True,
            'timestamp': t_valid + 1.0
        })
        self.assertFalse(ok_flood)
        self.assertEqual(res_flood['code'], 'ROUTE_RATE_LIMITED')

        # 5. Stale to_patient route cannot overwrite newer to_hospital route after phase change
        st_res = self.client.post(f'/api/ambulance/{amb_id}/status', json={
            'status': 'en_route_to_hospital',
            'emergency_id': emg_id,
            'tracking_token': emg['tracking_token']
        })
        self.assertEqual(st_res.status_code, 200)
        hosp_loc = ACTIVE_EMERGENCIES[emg_id]['hospital_location']
        ACTIVE_EMERGENCIES[emg_id]['route_geometry'] = [
            {'lat': 12.8725, 'lng': 74.8440},
            {'lat': hosp_loc['lat'], 'lng': hosp_loc['lng']}
        ]
        _route_update_limits[emg_id] = 0.0  # Even without cooldown, wrong phase/stale route must be ignored!
        time.sleep(0.8)
        ok_after, p_after = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': emg['tracking_token'],
            'latitude': 12.8726,
            'longitude': 74.8441,
            'phase': 'to_patient',
            'route_geometry': valid_route,
            'route_recalculated': True,
            'timestamp': t_valid + 3.0
        })
        self.assertTrue(ok_after)
        self.assertFalse(p_after['route_recalculated'])
        self.assertAlmostEqual(ACTIVE_EMERGENCIES[emg_id]['route_geometry'][-1]['lat'], hosp_loc['lat'], places=4)

    def test_tracking_subscribe_authorization_and_global_coords_and_osrm_fallback(self):
        """Require trackingToken on tracking:subscribe; support global coords (London/Tokyo); preserve fallback vs OSRM ETA labels."""
        from unittest.mock import patch
        import app as app_mod

        # 1. Global arbitrary coordinates (London, UK: 51.5074, -0.1278) & OSRM NoRoute / timeout fallback transparency
        app_mod._osrm_cache.clear()
        with patch('urllib.request.urlopen', side_effect=TimeoutError('OSRM timed out')):
            res_uk = self.client.post('/api/emergency', json={
                'type': 'Stroke',
                'location': {'lat': 51.5074, 'lng': -0.1278}
            })
            self.assertEqual(res_uk.status_code, 200)
            uk = res_uk.get_json()
            self.assertEqual(uk['route_source'], 'unavailable')
            self.assertIsNone(uk['route_geometry'])  # Never fabricates fake straight-line geometry
            self.assertEqual(uk['eta_source'], 'estimated_fallback')
            self.assertTrue(uk['eta_is_estimate'])
            self.assertIsNotNone(uk['ml_eta'])

        # 2. Global arbitrary coordinates (Tokyo, Japan: 35.6762, 139.6503) with OSRM NoRoute response
        class FakeNoRouteResp:
            status = 200
            def read(self):
                return json.dumps({'code': 'NoRoute', 'routes': []}).encode('utf-8')
            def __enter__(self): return self
            def __exit__(self, *args): return False

        with patch('urllib.request.urlopen', return_value=FakeNoRouteResp()):
            r_nr = self.client.post('/api/route', json={
                'origin': {'lat': 35.6762, 'lng': 139.6503},
                'destination': {'lat': 35.6895, 'lng': 139.6917}
            })
            self.assertEqual(r_nr.status_code, 503)
            self.assertEqual(r_nr.get_json()['source'], 'unavailable')

        # 3. tracking:subscribe rejects missing or wrong token cleanly with UNAUTHORIZED
        unauth_sock = socketio.test_client(app)
        unauth_sock.emit('tracking:subscribe', {'emergencyId': uk['emergency_id']})
        recs = unauth_sock.get_received()
        err_events = [e for e in recs if e['name'] == 'tracking:error']
        self.assertTrue(any(e['args'][0]['code'] == 'UNAUTHORIZED' for e in err_events))
        unauth_sock.disconnect()

    # ---------------------------------------------------------
    # TEST SUITE J: Tracking Auth, Room Isolation & Location Integrity
    # ---------------------------------------------------------
    def test_auth_gps_updates_missing_incorrect_and_valid_tokens(self):
        """Req 1-3: GPS updates with missing or incorrect tracking tokens are rejected; valid token succeeds."""
        emg = self._create_test_emergency()
        emg_id = emg['emergency_id']
        amb_id = emg['ambulance']['id']
        valid_tok = emg['tracking_token']

        # 1. Missing tracking token rejected on direct processor, socket, and REST
        ok_missing, res_missing = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'latitude': 12.8740,
            'longitude': 74.8450,
            'timestamp': time.time()
        })
        self.assertFalse(ok_missing)
        self.assertEqual(res_missing['code'], 'UNAUTHORIZED')

        sock = socketio.test_client(app)
        sock.emit('update_location', {
            'role': 'driver',
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tripId': f"trip_{emg_id}",
            'lat': 12.8740,
            'lng': 74.8450,
            'timestamp': time.time()
        })
        sock_errs = [e for e in sock.get_received() if e['name'] == 'tracking:error']
        self.assertTrue(any(e['args'][0]['code'] == 'UNAUTHORIZED' for e in sock_errs))

        rest_missing = self.client.patch(f'/api/ambulances/{amb_id}/location', json={
            'emergency_id': emg_id,
            'lat': 12.8740,
            'lng': 74.8450
        })
        self.assertEqual(rest_missing.status_code, 401)

        # 2. Incorrect / cross-emergency token rejected
        other_emg = self._create_test_emergency()
        ok_wrong, res_wrong = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': other_emg['tracking_token'],
            'latitude': 12.8740,
            'longitude': 74.8450,
            'timestamp': time.time()
        })
        self.assertFalse(ok_wrong)
        self.assertEqual(res_wrong['code'], 'UNAUTHORIZED')

        sock.emit('join_ambulance', {
            'ambulance_id': amb_id,
            'lat': 12.8740,
            'lng': 74.8450
        })
        join_errs = [e for e in sock.get_received() if e['name'] == 'tracking:error']
        self.assertTrue(any(e['args'][0]['code'] == 'UNAUTHORIZED' for e in join_errs))

        # 3. Valid token succeeds
        ok_valid, res_valid = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': valid_tok,
            'latitude': 12.8740,
            'longitude': 74.8450,
            'timestamp': time.time()
        })
        self.assertTrue(ok_valid)
        self.assertEqual(res_valid['lat'], 12.8740)
        sock.disconnect()

    def test_auth_join_trip_subscribe_and_unknown_emergency_rooms(self):
        """Req 4-8: join_trip & tracking:subscribe reject missing/wrong/unknown IDs and only join on valid token."""
        emg = self._create_test_emergency()
        emg_id = emg['emergency_id']
        trip_id = emg['trip_id']
        amb_id = emg['ambulance']['id']
        valid_tok = emg['tracking_token']

        # 4. join_trip without token rejected and does not join room
        no_tok_sock = socketio.test_client(app)
        no_tok_sock.emit('join_trip', {'tripId': trip_id})
        recs_no_tok = no_tok_sock.get_received()
        self.assertTrue(any(e['name'] == 'tracking:error' and e['args'][0]['code'] == 'UNAUTHORIZED' for e in recs_no_tok))

        # 5. join_trip with incorrect token rejected and does not join room
        bad_tok_sock = socketio.test_client(app)
        bad_tok_sock.emit('join_trip', {'tripId': trip_id, 'trackingToken': 'wrong-token-xyz'})
        recs_bad_tok = bad_tok_sock.get_received()
        self.assertTrue(any(e['name'] == 'tracking:error' and e['args'][0]['code'] == 'UNAUTHORIZED' for e in recs_bad_tok))

        # 7. Unknown emergency IDs cannot join tracking rooms
        unk_sock = socketio.test_client(app)
        unk_sock.emit('join_trip', {'tripId': 'trip_nonexistent-id-999', 'trackingToken': valid_tok})
        recs_unk = unk_sock.get_received()
        self.assertTrue(any(e['name'] == 'tracking:error' and e['args'][0]['code'] == 'EMERGENCY_NOT_FOUND' for e in recs_unk))

        # 8. tracking:subscribe & start_tracking reject unauthorized clients
        sub_unauth = socketio.test_client(app)
        sub_unauth.emit('tracking:subscribe', {'emergencyId': emg_id, 'trackingToken': 'invalid-token'})
        sub_errs = sub_unauth.get_received()
        self.assertTrue(any(e['name'] == 'tracking:error' and e['args'][0]['code'] == 'UNAUTHORIZED' for e in sub_errs))
        sub_unauth.emit('start_tracking', {'emergencyId': emg_id})
        start_errs = sub_unauth.get_received()
        self.assertTrue(any(e['name'] == 'tracking:error' and e['args'][0]['code'] == 'UNAUTHORIZED' for e in start_errs))

        # 6. join_trip with correct token succeeds and receives snapshot + subsequent broadcast
        auth_sock = socketio.test_client(app)
        auth_sock.emit('join_trip', {'tripId': trip_id, 'trackingToken': valid_tok})
        auth_recs = auth_sock.get_received()
        self.assertTrue(any(e['name'] == 'tracking:initial_state' for e in auth_recs))

        time.sleep(0.8)
        ok_move, _ = process_location_update({
            'ambulance_id': amb_id,
            'emergency_id': emg_id,
            'tracking_token': valid_tok,
            'latitude': 12.8745,
            'longitude': 74.8455,
            'timestamp': time.time()
        })
        self.assertTrue(ok_move)

        # Authorized client receives broadcast; unauthorized clients MUST receive zero broadcasts
        self.assertTrue(any(e['name'] == 'location_broadcast' for e in auth_sock.get_received()))
        self.assertFalse(any(e['name'] == 'location_broadcast' for e in no_tok_sock.get_received()))
        self.assertFalse(any(e['name'] == 'location_broadcast' for e in bad_tok_sock.get_received()))
        self.assertFalse(any(e['name'] == 'location_broadcast' for e in sub_unauth.get_received()))

        no_tok_sock.disconnect()
        bad_tok_sock.disconnect()
        unk_sock.disconnect()
        sub_unauth.disconnect()
        auth_sock.disconnect()

    def test_snapshot_header_auth_and_no_patient_location_fallback(self):
        """Req 9-12: Snapshot requires header X-Tracking-Token (rejects missing/wrong/query-only); null ambulance loc when no fix."""
        emg = self._create_test_emergency()
        emg_id = emg['emergency_id']
        amb_id = emg['ambulance']['id']
        valid_tok = emg['tracking_token']

        # Clear all ambulance GPS sources to simulate waiting/no GPS fix yet
        ACTIVE_EMERGENCIES[emg_id]['ambulance_location'] = None
        ACTIVE_EMERGENCIES[emg_id]['tracking'] = {'status': 'waiting', 'latest_location': {}}
        for a in fetch_ambulances():
            if a['id'] == amb_id:
                a['location'] = None

        # 9. Missing token -> 401
        res_no_tok = self.client.get(f'/api/emergency/{emg_id}')
        self.assertEqual(res_no_tok.status_code, 401)

        # 10. Wrong token -> 401; URL query param only -> 401 (header required)
        res_wrong = self.client.get(f'/api/emergency/{emg_id}', headers={'X-Tracking-Token': 'wrong-tok'})
        self.assertEqual(res_wrong.status_code, 401)
        res_query_only = self.client.get(f'/api/emergency/{emg_id}?tracking_token={valid_tok}')
        self.assertEqual(res_query_only.status_code, 401)

        # 11 & 12. Valid X-Tracking-Token header -> 200; ambulance location MUST be None, never patient_location
        res_ok = self.client.get(f'/api/emergency/{emg_id}', headers={'X-Tracking-Token': valid_tok})
        self.assertEqual(res_ok.status_code, 200)
        snap = res_ok.get_json()
        self.assertIsNone(snap['ambulance_location'])
        self.assertIsNone(snap['ambulance']['location'])
        self.assertIn(snap['tracking_status'], ('waiting', 'unavailable'))
        self.assertIsNotNone(snap['patient_location'])

        # Same guarantee in socket tracking:subscribe and join_trip
        sock = socketio.test_client(app)
        sock.emit('tracking:subscribe', {'emergencyId': emg_id, 'trackingToken': valid_tok})
        sub_snaps = [e['args'][0] for e in sock.get_received() if e['name'] == 'tracking:initial_state']
        self.assertTrue(len(sub_snaps) >= 1)
        self.assertIsNone(sub_snaps[0]['location'])
        self.assertIn(sub_snaps[0]['tracking_status'], ('waiting', 'unavailable'))

        sock.emit('join_trip', {'tripId': f'trip_{emg_id}', 'trackingToken': valid_tok})
        join_snaps = [e['args'][0] for e in sock.get_received() if e['name'] == 'tracking:initial_state']
        self.assertTrue(len(join_snaps) >= 1)
        self.assertIsNone(join_snaps[0]['location'])
        self.assertIn(join_snaps[0]['trackingStatus'], ('waiting', 'unavailable'))
        sock.disconnect()

    def test_hospital_room_authorization_and_legitimate_workflows(self):
        """Req 13-14: Unauthorized hospitals & other hospitals cannot receive emergencies; authorized Citizen/Driver/Hospital flow works."""
        import app as app_mod
        hospitals = self.client.get('/api/hospitals').get_json()
        target_hosp = hospitals[0]
        other_hosp = hospitals[1] if len(hospitals) > 1 else hospitals[0]

        # 13a. Unauthenticated hospital socket trying to join target hospital MUST be rejected
        unauth_hosp = socketio.test_client(app)
        unauth_hosp.emit('join_hospital', {'hospital_id': target_hosp['id']})
        unauth_recs = unauth_hosp.get_received()
        self.assertTrue(any(e['name'] == 'hospital:error' and e['args'][0]['code'] == 'UNAUTHORIZED' for e in unauth_recs))

        # 13b. Authenticate hospital B (other_hosp) properly; should NOT receive hospital A emergencies
        auth_res = self.client.post('/api/hospital/verify-passcode', json={'passcode': '1234'})
        self.assertEqual(auth_res.status_code, 200)
        hosp_token = auth_res.get_json()['hospital_token']

        hosp_b_sock = socketio.test_client(app)
        hosp_a_sock = socketio.test_client(app)
        driver_sock = socketio.test_client(app)
        other_driver_sock = socketio.test_client(app)

        hosp_b_sock.emit('join_hospital', {'hospital_id': other_hosp['id'], 'hospital_token': hosp_token})
        hosp_a_sock.emit('join_hospital', {'hospital_id': target_hosp['id'], 'hospital_token': hosp_token})
        _ = hosp_b_sock.get_received()
        _ = hosp_a_sock.get_received()

        # Assign nearest ambulance near target_hosp; join both driver sockets to respective rooms
        ambs = fetch_ambulances()
        nearest_expected = min(ambs, key=lambda a: app_mod.calculate_distance(target_hosp['location'], a['location']))
        other_amb = next(a for a in ambs if a['id'] != nearest_expected['id'])
        driver_sock.emit('join_ambulance', {'ambulance_id': nearest_expected['id']})
        other_driver_sock.emit('join_ambulance', {'ambulance_id': other_amb['id']})
        _ = driver_sock.get_received()
        _ = other_driver_sock.get_received()

        # Citizen triggers emergency at target_hosp location
        res = self.client.post('/api/emergency', json={
            'type': 'Heart Attack',
            'location': target_hosp['location']
        })
        self.assertEqual(res.status_code, 200)
        emg = res.get_json()
        emg_id = emg['emergency_id']
        tok = emg['tracking_token']
        self.assertTrue(len(tok) >= 24)
        self.assertEqual(emg['hospital']['id'], target_hosp['id'])

        # Unauthenticated hospital and hospital B MUST NOT receive hospital_new_emergency
        self.assertFalse(any(e['name'] == 'hospital_new_emergency' for e in unauth_hosp.get_received()))
        if other_hosp['id'] != target_hosp['id']:
            self.assertFalse(any(e['name'] == 'hospital_new_emergency' for e in hosp_b_sock.get_received()))

        # Other unassigned ambulance MUST NOT receive new_assignment
        self.assertFalse(any(e['name'] == 'new_assignment' for e in other_driver_sock.get_received()))

        # Authorized Hospital A and assigned Driver receive emergency with identical preserved token
        hosp_a_events = [e for e in hosp_a_sock.get_received() if e['name'] == 'hospital_new_emergency']
        driver_events = [e for e in driver_sock.get_received() if e['name'] == 'new_assignment']
        self.assertTrue(len(hosp_a_events) >= 1)
        self.assertTrue(len(driver_events) >= 1)
        self.assertEqual(hosp_a_events[0]['args'][0]['tracking_token'], tok)
        self.assertEqual(driver_events[0]['args'][0]['tracking_token'], tok)

        # 14. End-to-end authorized workflow: Citizen join, Driver GPS stream, Hospital ER ack & admit (token preserved!)
        citizen_sock = socketio.test_client(app)
        citizen_sock.emit('join_trip', {'tripId': emg['trip_id'], 'trackingToken': tok})
        hosp_a_sock.emit('join_trip', {'tripId': emg['trip_id'], 'trackingToken': tok})
        _ = citizen_sock.get_received()
        _ = hosp_a_sock.get_received()

        acc = self.client.post(
            f"/api/ambulance/{emg['ambulance']['id']}/respond",
            headers={'X-Tracking-Token': tok},
            json={'accepted': True, 'emergency_id': emg_id}
        )
        self.assertEqual(acc.status_code, 200)
        self.assertEqual(ACTIVE_EMERGENCIES[emg_id]['tracking_token'], tok)

        time.sleep(0.8)
        driver_sock.emit('update_location', {
            'role': 'driver',
            'ambulance_id': emg['ambulance']['id'],
            'emergency_id': emg_id,
            'tripId': emg['trip_id'],
            'trackingToken': tok,
            'lat': target_hosp['location']['lat'] + 0.002,
            'lng': target_hosp['location']['lng'] + 0.002,
            'speed': 40.0,
            'heading': 180,
            'timestamp': time.time()
        })
        time.sleep(0.15)
        self.assertTrue(any(e['name'] == 'location_broadcast' for e in citizen_sock.get_received()))

        ack_res = self.client.post(
            '/api/hospital/acknowledge-emergency',
            headers={'X-Hospital-Token': hosp_token},
            json={'emergency_id': emg_id, 'hospital_id': target_hosp['id'], 'er_bay': 'Bay 2'}
        )
        self.assertEqual(ack_res.status_code, 200)
        self.assertTrue(any(e['name'] == 'er_acknowledged' for e in citizen_sock.get_received()))

        admit_res = self.client.post(
            '/api/hospital/admit-patient',
            headers={'X-Hospital-Token': hosp_token},
            json={'emergency_id': emg_id, 'hospital_id': target_hosp['id'], 'bed_type': 'icu'}
        )
        self.assertEqual(admit_res.status_code, 200)
        self.assertTrue(any(e['name'] == 'patient_admitted' for e in citizen_sock.get_received()))
        self.assertEqual(ACTIVE_EMERGENCIES[emg_id]['tracking_token'], tok)

        unauth_hosp.disconnect()
        hosp_b_sock.disconnect()
        hosp_a_sock.disconnect()
        driver_sock.disconnect()
        other_driver_sock.disconnect()
        citizen_sock.disconnect()

if __name__ == '__main__':
    unittest.main()
