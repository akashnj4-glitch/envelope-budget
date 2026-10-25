from sqlmodel import Session, select, desc
from models import Envelope, Transaction, EnvelopeType
import json

def get_envelope_summary(session: Session, envelope_id: int) -> dict:
    envelope = session.get(Envelope, envelope_id)
    if not envelope:
        return None
    
    # 1. Fetch all transactions for this envelope
    statement = select(Transaction).where(Transaction.envelope_id == envelope_id)
    transactions = session.exec(statement).all()
    
    # 2. Calculate Total Spent
    total_spent = sum(t.amount for t in transactions)
    
    # 3. Core Zero-Based Math
    live_balance = envelope.allocated - total_spent
    deficit = max(0.0, envelope.target - live_balance)
    
    return {
        "id": envelope.id,
        "name": envelope.name,
        "type": envelope.category_type,
        "target": envelope.target,
        "monthly_target": envelope.monthly_target,
        "allocated": envelope.allocated,
        "spent": total_spent,
        "live_balance": live_balance,
        "deficit": deficit
    }

def get_all_summaries(session: Session) -> list[dict]:
    envelopes = session.exec(select(Envelope).order_by(Envelope.position)).all()
    summaries = [get_envelope_summary(session, env.id) for env in envelopes]
    
    # 1. Calculate total overspending (all negative balances in EXPENSE envelopes)
    total_overspend = 0.0
    for env in summaries:
        if env["type"] == EnvelopeType.EXPENSE and env["live_balance"] < 0:
            # If balance is -100, we add 100 to the total overspend tally
            total_overspend += abs(env["live_balance"])
            
    # 2. Find the Buffer envelope and subtract the total overspend from its balance
    for env in summaries:
        if env["name"] == "Buffer":
            env["live_balance"] -= total_overspend
            break
            
    return summaries

def log_transaction(session: Session, envelope_id: int, amount: float, note: str = ""):
    # 1. Get the envelope and check its current balance
    envelope = session.get(Envelope, envelope_id)
    if envelope:
        summary = get_envelope_summary(session, envelope_id)
        current_balance = summary["live_balance"]

        # 2. If the transaction exceeds the balance, transfer from Buffer
        if amount > current_balance:
            shortfall = amount - current_balance
            
            statement = select(Envelope).where(Envelope.name == "Buffer")
            buffer_env = session.exec(statement).first()
            
            if buffer_env:
                # Get the Buffer's actual live balance to check for sufficient funds
                buffer_summary = get_envelope_summary(session, buffer_env.id)
                
                # SAFEGUARD: Abort transaction if Buffer cannot cover it
                if shortfall > buffer_summary["live_balance"]:
                    return False 
                
                # Deduct shortfall from Buffer and add to current envelope
                buffer_env.allocated -= shortfall
                envelope.allocated += shortfall
                session.add(buffer_env)
                session.add(envelope)

    # 3. Log the transaction normally
    new_transaction = Transaction(envelope_id=envelope_id, amount=amount, note=note)
    session.add(new_transaction)
    session.commit()
    session.refresh(new_transaction)
    return new_transaction

def get_all_transactions(session: Session) -> list[Transaction]:
    # Fetch all transactions ordered by newest first
    statement = select(Transaction).order_by(desc(Transaction.timestamp))
    return session.exec(statement).all()

def get_transaction(session: Session, transaction_id: int):
    return session.get(Transaction, transaction_id)

def update_transaction(session: Session, transaction_id: int, amount: float, envelope_id: int, note: str):
    transaction = session.get(Transaction, transaction_id)
    if transaction:
        transaction.amount = amount
        transaction.envelope_id = envelope_id
        transaction.note = note
        session.add(transaction)
        session.commit()
        session.refresh(transaction)
    return transaction

def delete_transaction(session: Session, transaction_id: int):
    transaction = session.get(Transaction, transaction_id)
    if transaction:
        # If it's an allocation, reverse the math on all envelopes first
        if transaction.is_allocation:
            allocations = json.loads(transaction.allocation_data)
            for str_env_id, amount in allocations.items():
                envelope = session.get(Envelope, int(str_env_id))
                if envelope:
                    envelope.allocated -= amount
                    session.add(envelope)
        
        # Then delete the transaction log
        session.delete(transaction)
        session.commit()

def allocate_funds(session: Session, allocations: dict[int, float]):
    total_allocated = sum(allocations.values())
    if total_allocated <= 0:
        return

    # 1. Add the money to the envelopes
    for env_id, amount in allocations.items():
        if amount > 0:
            envelope = session.get(Envelope, env_id)
            if envelope:
                envelope.allocated += amount
                session.add(envelope)
    
    # 2. Log the single master transaction
    allocation_txn = Transaction(
        amount=total_allocated,
        envelope_id=None,
        note="Income Allocation",
        is_allocation=True,
        allocation_data=json.dumps(allocations) # Hides the breakdown here
    )
    session.add(allocation_txn)
    session.commit()

def create_envelope(session: Session, name: str, category_type: EnvelopeType, target: float, monthly_target: float):
    # 1. Check if an envelope with this name already exists
    statement = select(Envelope).where(Envelope.name == name)
    existing = session.exec(statement).first()
    
    if existing:
        return False
        
    # 2. If it is unique, proceed with creating it, including the monthly target
    new_env = Envelope(
        name=name, 
        category_type=category_type, 
        target=target, 
        monthly_target=monthly_target, 
        allocated=0.0
    )
    session.add(new_env)
    session.commit()
    session.refresh(new_env)
    return new_env

def update_envelope(session: Session, envelope_id: int, name: str, target: float, monthly_target: float):
    envelope = session.get(Envelope, envelope_id)
    if not envelope:
        return False, "Envelope not found."
    
    # If you are changing the name, check if the new name is already taken
    if envelope.name != name:
        statement = select(Envelope).where(Envelope.name == name)
        existing = session.exec(statement).first()
        if existing:
            return False, f"An envelope named '{name}' already exists."
    
    # Apply the updates
    envelope.name = name
    envelope.target = target
    envelope.monthly_target = monthly_target
    
    session.add(envelope)
    session.commit()
    session.refresh(envelope)
    
    return True, envelope

def delete_envelope(session: Session, envelope_id: int):
    envelope = session.get(Envelope, envelope_id)
    if envelope:
        # Delete associated transactions first to prevent foreign key errors
        for txn in envelope.transactions:
            session.delete(txn)
            
        # Delete the envelope itself
        session.delete(envelope)
        session.commit()

def transfer_funds(session: Session, from_envelope_id: int, to_envelope_id: int, amount: float):
    if amount <= 0 or from_envelope_id == to_envelope_id:
        return False

    from_env = session.get(Envelope, from_envelope_id)
    to_env = session.get(Envelope, to_envelope_id)

    if not from_env or not to_env:
        return False

    # Backend safeguard: ensure the source has enough funds
    summary = get_envelope_summary(session, from_envelope_id)
    if summary["live_balance"] < amount:
        return False

    # 1. Shift the allocated pools directly
    from_env.allocated -= amount
    to_env.allocated += amount
    
    session.add(from_env)
    session.add(to_env)

    # 2. Auto-generate the transaction note
    auto_note = f"Transfer ({from_env.name} to {to_env.name})"

    # 3. Log the transfer using your existing allocation schema
    transfer_data = {
        str(from_envelope_id): -amount,
        str(to_envelope_id): amount
    }
    
    transfer_txn = Transaction(
        amount=amount,
        envelope_id=None,
        note=auto_note, # Saves the auto-generated string here
        is_allocation=True,
        allocation_data=json.dumps(transfer_data)
    )
    
    session.add(transfer_txn)
    session.commit()
    return True