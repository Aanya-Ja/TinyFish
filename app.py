import streamlit as st
import radar

st.set_page_config(page_title="TinyFish x GDG Build Day", layout="wide")
st.title("TinyFish x GDG Build Day")
t1, t2, t3 = st.tabs(["Hackathon Radar", "Internship Finder", "Gadget Price Checker"])
with t1:
    radar.render()
with t2:
    st.info("Internship Finder coming soon")
import gadgets
with t3:
    gadgets.render()
