const funding = document.querySelector('[data-payment-form="add"]');

if (funding) {
  const amount = funding.elements.amount;
  const button = funding.querySelector('button');
  const dollars = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
  const updateAmount = () => {
    const value = amount.value;
    button.textContent = /^\d{1,7}(\.\d{1,2})?$/.test(value) && Number(value) > 0
      ? `Add ${dollars.format(Number(value))}`
      : 'Add money';
  };
  amount.addEventListener('input', updateAmount);
  updateAmount();
}
