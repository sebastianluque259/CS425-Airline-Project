from datetime import date, datetime, timedelta
from decimal import Decimal
from collections import defaultdict

SCHEMA_REQUIREMENTS = "Uses Flight, Booking, BookingFlight and Credit_Card from phaseii.sql."


def _require_date(value, name):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be YYYY-MM-DD.")


def _load_flights(conn, start_date, end_date):
    """Return scheduled flights with available seats by cabin."""
    query = """
        SELECT f.airline_code, f.flight_number, f.flight_date,
               f.departure_airport, f.destination_airport,
               f.departure_time, f.arrival_time,
               f.economy_price, f.first_price,
               f.economy_capacity -
                 COUNT(b.booking_id) FILTER (WHERE b.class = 'Economy') AS economy_left,
               f.first_capacity -
                 COUNT(b.booking_id) FILTER (WHERE b.class = 'First') AS first_left
        FROM Flight f
        LEFT JOIN BookingFlight b
          ON b.airline_code = f.airline_code
         AND b.flight_number = f.flight_number
         AND b.flight_date = f.flight_date
        WHERE f.flight_date BETWEEN %s AND %s
        GROUP BY f.airline_code, f.flight_number, f.flight_date,
                 f.departure_airport, f.destination_airport,
                 f.departure_time, f.arrival_time, f.economy_price,
                 f.first_price, f.economy_capacity, f.first_capacity
    """
    with conn.cursor() as cur:
        cur.execute(query, (start_date, end_date))
        rows = cur.fetchall()
    flights = []
    for code, number, day, origin, destination, start, finish, ep, fp, el, fl in rows:
        if finish <= start:
            continue
        flights.append({
            'airline_code': code.strip(), 'flight_number': number,
            'flight_date': day, 'from': origin.strip(), 'to': destination.strip(),
            'departure': start, 'arrival': finish,
            'economy_price': ep, 'first_price': fp,
            'economy_available': el > 0, 'first_available': fl > 0,
        })
    return flights


def _itineraries(flights, origin, destination, travel_date, max_connections,
                 max_hours, max_price, min_layover_minutes):
    by_origin = defaultdict(list)
    for flight in flights:
        by_origin[flight['from']].append(flight)
    for group in by_origin.values():
        group.sort(key=lambda f: f['departure'])
    results = []

    def visit(airport, legs, visited):
        if len(legs) > max_connections:
            return
        earliest = (legs[-1]['arrival'] + timedelta(minutes=min_layover_minutes)) if legs else None
        for flight in by_origin.get(airport, []):
            if flight['to'] in visited or not (flight['economy_available'] or flight['first_available']):
                continue
            if earliest and flight['departure'] < earliest:
                continue
            if not legs and flight['departure'].date() != travel_date:
                continue
            path = legs + [flight]
            duration = (flight['arrival'] - path[0]['departure']).total_seconds() / 3600
            if max_hours is not None and duration > max_hours:
                continue
            prices = {}
            for cabin in ('economy', 'first'):
                if all(f[f'{cabin}_available'] and f[f'{cabin}_price'] is not None for f in path):
                    prices[cabin] = sum((f[f'{cabin}_price'] for f in path), Decimal('0'))
            if max_price is not None:
                prices = {k: v for k, v in prices.items() if v <= Decimal(str(max_price))}
            if not prices:
                continue
            if flight['to'] == destination:
                results.append({'legs': path, 'departure': path[0]['departure'],
                                'arrival': flight['arrival'], 'duration_hours': duration,
                                'connections': len(path) - 1, 'prices': prices})
            elif len(path) <= max_connections:
                visit(flight['to'], path, visited | {flight['to']})

    visit(origin, [], {origin})
    return results


def search_flight_connections(conn, departure_airport, destination_airport, departure_date,
                              return_date=None, max_connections=2, max_hours=None,
                              max_price=None, order_by='price', min_layover_minutes=45):
    """Search outbound and optional return journeys; returns {'outbound', 'return'}.

    A flight's initial departure must occur on the requested date. Connecting
    legs may depart on later dates. max_connections is per direction. max_price
    is per one-way itinerary, not combined round-trip fare.
    """
    origin, destination = departure_airport.strip().upper(), destination_airport.strip().upper()
    if not origin or not destination or origin == destination:
        raise ValueError('Enter two different airport codes.')
    outbound_date = _require_date(departure_date, 'Departure date')
    inbound_date = _require_date(return_date, 'Return date') if return_date else None
    if inbound_date and inbound_date < outbound_date:
        raise ValueError('Return date must not precede departure date.')
    if not isinstance(max_connections, int) or not 0 <= max_connections <= 5:
        raise ValueError('Connections must be an integer from 0 to 5.')
    if max_hours is not None and max_hours <= 0:
        raise ValueError('Maximum hours must be positive.')
    if max_price is not None and Decimal(str(max_price)) < 0:
        raise ValueError('Maximum price must not be negative.')
    if order_by not in ('price', 'duration'):
        raise ValueError("order_by must be 'price' or 'duration'.")
    if min_layover_minutes < 0:
        raise ValueError('Minimum layover must not be negative.')
    last_date = max(outbound_date, inbound_date or outbound_date) + timedelta(days=7)
    flights = _load_flights(conn, outbound_date, last_date)

    def ordered(start, end, day):
        matches = _itineraries(flights, start, end, day, max_connections,
                               max_hours, max_price, min_layover_minutes)
        if order_by == 'price':
            matches.sort(key=lambda x: (min(x['prices'].values()), x['duration_hours']))
        else:
            matches.sort(key=lambda x: (x['duration_hours'], min(x['prices'].values())))
        return matches

    return {'outbound': ordered(origin, destination, outbound_date),
            'return': ordered(destination, origin, inbound_date) if inbound_date else []}


def format_connection(connection, number=None):
    """Human-readable connection summary for the terminal menu."""
    prefix = f'{number}. ' if number is not None else ''
    fares = ' | '.join(f'{cabin.title()}: ${price:.2f}'
                       for cabin, price in connection['prices'].items())
    return (f"{prefix}{connection['legs'][0]['from']} -> {connection['legs'][-1]['to']} | "
            f"{connection['departure']} to {connection['arrival']} | "
            f"{connection['duration_hours']:.2f} hours | "
            f"{connection['connections']} connection(s) | {fares}")


def connection_details(connection):
    """Show every leg's airport, start/end time, length and available prices."""
    lines = [format_connection(connection)]
    for i, leg in enumerate(connection['legs'], 1):
        hours = (leg['arrival'] - leg['departure']).total_seconds() / 3600
        fares = ', '.join(f'{c.title()} ${leg[c + "_price"]:.2f}'
                          for c in ('economy', 'first') if leg[c + '_available']
                          and leg[c + '_price'] is not None)
        lines.append(f"  Leg {i}: {leg['airline_code']} {leg['flight_number']} "
                     f"{leg['from']} -> {leg['to']} | {leg['departure']} to "
                     f"{leg['arrival']} | {hours:.2f} hours | {fares}")
    return '\n'.join(lines)


def book_connection(conn, email_address, connection, cabin, card_id):
    """Atomically reserve one seat on every leg of a selected connection.

    Rechecks capacity under row locks to prevent simultaneous overbooking.
    The chosen card must belong to the customer.
    """
    cabin = cabin.strip().title()
    if cabin not in ('Economy', 'First'):
        raise ValueError("Cabin must be Economy or First.")
    legs = connection.get('legs', [])
    if not legs or cabin.lower() not in connection.get('prices', {}):
        raise ValueError("This cabin is not available for the chosen connection.")
    keys = [(f['airline_code'], f['flight_number'], f['flight_date']) for f in legs]
    if len(keys) != len(set(keys)):
        raise ValueError("An itinerary cannot contain the same flight twice.")
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM Credit_Card WHERE card_id=%s AND email_address=%s",
                (card_id, email_address))
            if cur.fetchone() is None:
                raise ValueError("The selected payment method does not belong to this customer.")
            # Lock in consistent order across concurrent booking transactions.
            for code, number, day in sorted(keys):
                cur.execute("""
                    SELECT economy_capacity, first_capacity,
                           departure_time, arrival_time
                    FROM Flight
                    WHERE airline_code=%s AND flight_number=%s AND flight_date=%s
                    FOR UPDATE
                """, (code, number, day))
                row = cur.fetchone()
                if row is None:
                    raise ValueError("A selected flight no longer exists.")
                capacity = row[0] if cabin == 'Economy' else row[1]
                if row[2] <= datetime.now():
                    raise ValueError("A selected flight has already departed.")
                cur.execute("""
                    SELECT COUNT(*) FROM BookingFlight
                    WHERE airline_code=%s AND flight_number=%s
                      AND flight_date=%s AND class=%s
                """, (code, number, day, cabin))
                if cur.fetchone()[0] >= capacity:
                    raise ValueError("A selected flight is now fully booked in this cabin.")
            cur.execute(
                "INSERT INTO Booking (email_address) VALUES (%s) RETURNING booking_id",
                (email_address,))
            booking_id = cur.fetchone()[0]
            for code, number, day in keys:
                cur.execute("""
                    INSERT INTO BookingFlight
                    (booking_id, airline_code, flight_number, flight_date, class, card_id)
                    VALUES (%s, %s, %s, %s, %s, %s)
                """, (booking_id, code, number, day, cabin, card_id))
            return booking_id


def list_bookings(conn, email_address):
    """Return a customer's bookings, including each flight and its class."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT b.booking_id, bf.airline_code, bf.flight_number,
                   bf.flight_date, bf.class, bf.card_id,
                   f.departure_airport, f.destination_airport,
                   f.departure_time, f.arrival_time,
                   CASE WHEN bf.class = 'Economy'
                        THEN f.economy_price ELSE f.first_price END AS price
            FROM Booking b
            JOIN BookingFlight bf ON bf.booking_id = b.booking_id
            JOIN Flight f ON f.airline_code = bf.airline_code
                         AND f.flight_number = bf.flight_number
                         AND f.flight_date = bf.flight_date
            WHERE b.email_address = %s
            ORDER BY b.booking_id, f.departure_time
        """, (email_address,))
        fields = [col.name for col in cur.description]
        return [dict(zip(fields, row)) for row in cur.fetchall()]


def cancel_booking(conn, email_address, booking_id):
    """Cancel an owned booking and release its seats by deleting its legs."""
    with conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT booking_id FROM Booking
                WHERE booking_id=%s AND email_address=%s FOR UPDATE
            """, (booking_id, email_address))
            if cur.fetchone() is None:
                raise ValueError("Booking not found for this customer.")
            # Lock associated flights to serialize with seat reservations.
            cur.execute("""
                SELECT airline_code, flight_number, flight_date
                FROM BookingFlight WHERE booking_id=%s
                ORDER BY airline_code, flight_number, flight_date
            """, (booking_id,))
            keys = cur.fetchall()
            for code, number, day in keys:
                cur.execute("""
                    SELECT 1 FROM Flight
                    WHERE airline_code=%s AND flight_number=%s AND flight_date=%s
                    FOR UPDATE
                """, (code, number, day))
            cur.execute("DELETE FROM BookingFlight WHERE booking_id=%s", (booking_id,))
            cur.execute(
                "DELETE FROM Booking WHERE booking_id=%s AND email_address=%s",
                (booking_id, email_address))
            return True


def flight_menu(conn, email_address):
    """Terminal workflow for searching, booking, viewing and cancelling."""
    from customer_payments import list_credit_cards

    def choose(prompt, default=None):
        value = input(prompt).strip()
        return value if value else default

    def show_and_book(results, label):
        if not results:
            print(f"No available {label.lower()} connections.")
            return
        print(f"\\n{label} connections:")
        for i, item in enumerate(results, 1):
            print(format_connection(item, i))
        selected = choose("Connection number for details (Enter to return): ")
        if not selected:
            return
        if not selected.isdigit() or not 1 <= int(selected) <= len(results):
            print("Invalid connection number.")
            return
        item = results[int(selected) - 1]
        print(connection_details(item))
        if choose("Book this connection? (y/N): ", "n").lower() != "y":
            return
        cabin = choose("Cabin (Economy/First): ", "Economy").title()
        if cabin.lower() not in item['prices']:
            print("That cabin is not available for all legs.")
            return
        cards = list_credit_cards(conn, email_address)
        if not cards:
            print("Add a payment method in Account Menu first.")
            return
        for card_id, address in cards:
            print(f"Card ID {card_id}: {address}")
        card_text = choose("Payment card ID: ")
        if not card_text or not card_text.isdigit():
            print("Invalid card ID.")
            return
        if choose("Confirm booking? (y/N): ", "n").lower() != "y":
            print("Booking not confirmed.")
            return
        booking_id = book_connection(conn, email_address, item, cabin, int(card_text))
        print(f"Booking confirmed! Booking ID: {booking_id}")

    while True:
        print("\\n=== FLIGHT MENU ===")
        print("1. Search flight connections")
        print("2. View my bookings")
        print("3. Cancel a booking")
        print("0. Back to account menu")
        choice = choose("Choose: ")
        try:
            if choice == "0":
                return
            if choice == "1":
                origin = choose("Departure airport (IATA): ")
                destination = choose("Destination airport (IATA): ")
                day = choose("Departure date (YYYY-MM-DD): ")
                round_trip = choose("Search return flights? (y/N): ", "n").lower() == "y"
                return_day = choose("Return date (YYYY-MM-DD): ") if round_trip else None
                connections = int(choose("Maximum connections [2]: ", "2"))
                hours = choose("Maximum trip length in hours [no limit]: ")
                price = choose("Maximum price per direction [no limit]: ")
                order = choose("Order by price or duration [price]: ", "price").lower()
                results = search_flight_connections(
                    conn, origin, destination, day, return_day,
                    connections, float(hours) if hours else None,
                    Decimal(price) if price else None, order)
                show_and_book(results['outbound'], "Outbound")
                if round_trip:
                    show_and_book(results['return'], "Return")
            elif choice == "2":
                bookings = list_bookings(conn, email_address)
                if not bookings:
                    print("No bookings found.")
                    input("\nPress Enter to return to the Flight Menu...")
                for b in bookings:
                    print(f"Booking {b['booking_id']}: {b['airline_code']} "
                          f"{b['flight_number']} {b['departure_airport'].strip()} -> "
                          f"{b['destination_airport'].strip()} "
                          f"{b['departure_time']} to {b['arrival_time']} "
                          f"{b['class']} ${b['price']:.2f} (Card {b['card_id']})")
                    input("\nPress Enter to return to the Account Menu...")
            elif choice == "3":
                booking_id = choose("Booking ID to cancel: ")
                if not booking_id or not booking_id.isdigit():
                    print("Invalid booking ID.")
                elif choose("Confirm cancellation? (y/N): ", "n").lower() == "y":
                    cancel_booking(conn, email_address, int(booking_id))
                    print("Booking cancelled and seats released.")
            else:
                print("Invalid option.")
        except (ValueError, ArithmeticError) as exc:
            print(f"Error: {exc}")
        except Exception:
            conn.rollback()
            raise
